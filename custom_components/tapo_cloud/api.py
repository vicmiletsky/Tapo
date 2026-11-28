"""Async client for the TP-Link cloud V2 API (Kasa and Tapo clouds).

TP-Link runs two parallel cloud services for the same account:

  Kasa: https://n-wap.tplinkcloud.com     (appType Kasa_Android_Mix)
  Tapo: https://n-wap.i.tplinkcloud.com   (appType TP-Link_Tapo_Android)

Both use the same V2 protocol: every request is signed with HMAC-SHA1
using an app-level AccessKey/SecretKey pair, and device commands are
relayed to the device over its own cloud connection ("passthrough").

Because commands travel device->cloud, control keeps working even when
the device's local API is unreachable — e.g. after a firmware update
switched the device to the (still unsupported) TPAP local protocol.

The Tapo cloud differs from the Kasa cloud in a few ways that matter
(HallyAus/Tapo#1):

  * getAccountStatusAndUrl returns the V2 app server as appServerUrlV2;
    the legacy appServerUrl does not serve every V2 path.
  * The Tapo app lists devices with POST /api/v2/common/getDeviceListByPage
    (deviceTypeList + index/limit paging). The Kasa-style
    {"method": "getDeviceList"} is rejected with -20104 by some accounts.
  * Passthrough goes to /api/v2/common/passthrough with requestData as a
    JSON object.

Because none of this is officially documented, every Tapo request shape
is tried in order of preference, and the one the cloud accepts is
remembered.

Devices on TP-Link's newer IoT platform (device list "accessPlatform":
"IOT", e.g. recent P410M firmware) are listed by both clouds above, but
neither relays to them: they report status 0 and answer every
passthrough with -20571 "Device is offline". The Tapo app reaches them
through the "NBU" IoT cloud instead:

  * The account's server comes from POST /api/v2/common/getAppServiceUrl
    {"serviceIds": ["nbu.iot-app-server.app-v2"]}, e.g.
    https://euw1-app-server.iot.i.tplinknbu.com
  * Requests carry "Authorization: ut|<Tapo token>" and
    "app-cid: app:<appType>:<terminal id>" instead of a signature.
  * The cloud checks passthrough methods against a per-model schema
    (HTTP 400 MODEL_SCHEMA_CHECK_FAILED), so plugs are driven through the
    thing API as in the Tapo app: GET /v1/things?page=0 for online status,
    GET /v1/things/shadows?thingNames=<id> for the reported state,
    PATCH /v1/things/<id>/shadows {"state": {"desired": ...}, "version":
    n + 1} to switch, and GET /v1/things/<id>/usage for energy. Other
    methods go to POST /v1/things/<id>/services-sync as
    {"serviceId": "passthrough", "inputParams": {"requestData": ...}}.

Protocol details derived from the GPL-3.0 project
https://github.com/piekstra/tplink-cloud-api, and for the IoT cloud from
public client code (piekstra/tplink-cloud-cli, DafOwen/EnergyIOT,
ryancwalsh/baby_app, yude/tplink-tapo-power-grafana-cloud,
stoyanov-x/homebridge-tapo-stoyanov, ndroo/cameras, noriellecruz/ontapo).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import ssl
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp

_LOGGER = logging.getLogger(__name__)

KASA_HOST = "https://n-wap.tplinkcloud.com"
TAPO_HOST = "https://n-wap.i.tplinkcloud.com"

KASA_APP_TYPE = "Kasa_Android_Mix"
TAPO_APP_TYPE = "TP-Link_Tapo_Android"
APP_VER = "3.4.451"

# App-level signing keys from the official Android apps. These identify
# the client application, not the user account.
KASA_ACCESS_KEY = "e37525375f8845999bcc56d5e6faa76d"
KASA_SECRET_KEY = "314bc6700b3140ca80bc655e527cb062"
TAPO_ACCESS_KEY = "4d11b6b9d5ea4d19a829adbb9714b057"
TAPO_SECRET_KEY = "6ed7d97f3e73467f8a5bab90b577ba4c"

# Both official apps sign with this fixed timestamp.
SIGNING_TIMESTAMP = "9999999999"

PATH_ACCOUNT_STATUS = "/api/v2/account/getAccountStatusAndUrl"
PATH_LOGIN = "/api/v2/account/login"
PATH_REFRESH = "/api/v2/account/refreshToken"
PATH_MFA_LOGIN = "/api/v2/account/checkMFACodeAndLogin"
PATH_SEND_MFA_EMAIL = "/api/v2/account/getEmailVC4TerminalMFA"
PATH_TAPO_PASSTHROUGH = "/api/v2/common/passthrough"
PATH_TAPO_DEVICE_LIST = "/api/v2/common/getDeviceListByPage"
PATH_APP_SERVICE_URL = "/api/v2/common/getAppServiceUrl"

# TP-Link's newer IoT ("NBU") cloud.
NBU_SERVICE_ID = "nbu.iot-app-server.app-v2"
NBU_PATH_SERVICES_SYNC = "/v1/things/{thing}/services-sync"
NBU_PATH_THINGS = "/v1/things"
NBU_PATH_SHADOWS = "/v1/things/shadows"
NBU_PATH_THING_SHADOW = "/v1/things/{thing}/shadows"
NBU_PATH_USAGE = "/v1/things/{thing}/usage"
# The thing model: every property and service a device model supports.
NBU_PATH_THING_MODEL = "/v1/things/models/{model}"
NBU_PASSTHROUGH_SERVICE = "passthrough"
# A shadow write whose version is stale answers this code and the current
# version (data.curVersion).
NBU_VERSION_CONFLICT = 11000
# The IoT cloud checks each passthrough method against a per-model schema
# and answers HTTP 400 with this before the device sees the request.
NBU_SCHEMA_REJECTED = "MODEL_SCHEMA_CHECK_FAILED"
# HTTP statuses the IoT cloud answers when the device did not respond.
_NBU_DEVICE_TIMEOUT_STATUSES = {408, 504}
# SMART-protocol "unknown method" error, for methods the IoT cloud refuses.
SMART_ERR_UNKNOWN_METHOD = -1002
# Device-list accessPlatform of devices only the IoT cloud can reach.
ACCESS_PLATFORM_IOT = "IOT"
# Hosts the Tapo token may be sent to as an IoT-cloud server.
_NBU_TRUSTED_DOMAINS = ("tplinknbu.com", "tplinkcloud.com")

ERR_MFA_REQUIRED = -20677
ERR_TOKEN_EXPIRED = -20651
ERR_REFRESH_TOKEN_EXPIRED = -20655
ERR_WRONG_CREDENTIALS = -20601
ERR_ACCOUNT_LOCKED = -20675
# Outside of login, the Tapo app treats -20675 as an invalid token.
ERR_TOKEN_INVALID = -20675
# Too many failed sign-ins: password logins are refused for
# result.lockedMinutes. The Tapo app shows "locked for N minutes".
ERR_LOGIN_LOCKED = -20661
ERR_METHOD_NOT_FOUND = -20103
ERR_PARAMETER_NOT_FOUND = -20104
ERR_DEVICE_OFFLINE = -20571
# Device-level SMART protocol error: the relayed requestData was not JSON
# the device could parse.
ERR_DEVICE_MALFORMED_REQUEST = -1003

_TOKEN_ERRORS = {ERR_TOKEN_EXPIRED, ERR_TOKEN_INVALID}
# The cloud answers these when it does not know a method or misses a
# parameter, i.e. when we used a request shape this server does not serve.
_UNSUPPORTED_REQUEST_ERRORS = {ERR_METHOD_NOT_FOUND, ERR_PARAMETER_NOT_FOUND}
_UNSUPPORTED_HTTP_STATUSES = {404, 405}
# The IoT cloud answers an expired or unknown token with an HTTP status.
_TOKEN_HTTP_STATUSES = {401, 403}

# Cloud device-list "status" value for a device connected to the cloud.
_STATUS_ONLINE = 1

# deviceType values requested from the Tapo cloud's paged device list.
TAPO_LIST_DEVICE_TYPES = (
    "SMART.TAPOPLUG",
    "SMART.TAPOBULB",
    "SMART.TAPOSWITCH",
    "SMART.TAPOHUB",
    "SMART.TAPOROBOVAC",
    "SMART.TAPOCHIME",
    "SMART.TAPODOORBELL",
    "SMART.IPCAMERA",
    "SMART.KASAPLUG",
    "SMART.KASASWITCH",
    "SMART.KASAHUB",
    "IOT.SMARTPLUGSWITCH",
    "IOT.SMARTBULB",
    "IOT.IPCAMERA",
    "IOT.RANGEEXTENDER.SMARTPLUG",
)
# Fallback list of the controllable Tapo types, in case the cloud rejects
# a type it does not know.
TAPO_LIST_BASIC_DEVICE_TYPES = (
    "SMART.TAPOPLUG",
    "SMART.TAPOBULB",
    "SMART.TAPOSWITCH",
)
DEVICE_LIST_PAGE_SIZE = 20
_MAX_DEVICE_LIST_PAGES = 50

# Tapo device-list request shapes, in order of preference.
DEVICE_LIST_PAGED = "paged"
DEVICE_LIST_PAGED_BASIC = "paged_basic"
DEVICE_LIST_LEGACY = "legacy"
_TAPO_DEVICE_LIST_MODES = (
    DEVICE_LIST_PAGED,
    DEVICE_LIST_PAGED_BASIC,
    DEVICE_LIST_LEGACY,
)

# Tapo passthrough request shapes, in order of preference.
PASSTHROUGH_V2_OBJECT = "v2_object"
PASSTHROUGH_V2_STRING = "v2_string"
PASSTHROUGH_V1_OBJECT = "v1_object"
_TAPO_PASSTHROUGH_MODES = (
    PASSTHROUGH_V2_OBJECT,
    PASSTHROUGH_V2_STRING,
    PASSTHROUGH_V1_OBJECT,
)

# Device route through TP-Link's IoT cloud (next to "kasa" and "tapo").
ROUTE_NBU = "nbu"
# Device-list key holding the IoT cloud's online status for a device.
NBU_ONLINE_KEY = "iot_cloud_online"
# Sources of energy readings over the IoT cloud, in order of preference.
NBU_ENERGY_USAGE = "usage"
NBU_ENERGY_PASSTHROUGH = "passthrough"
NBU_ENERGY_PASSTHROUGH_WRAPPED = "passthrough_wrapped"
_NBU_ENERGY_MODES = (
    NBU_ENERGY_USAGE,
    NBU_ENERGY_PASSTHROUGH,
    NBU_ENERGY_PASSTHROUGH_WRAPPED,
)
# After an energy source timed out (the IoT cloud waits 10 s for the
# device), ask it again only after this many seconds, not on every poll.
NBU_USAGE_RETRY_AFTER = 600
# Device-list key holding the device's thing-model id, from the IoT cloud.
NBU_MODEL_KEY = "iot_cloud_model_id"
# Energy modes that call one of the model's own services.
NBU_ENERGY_SERVICE_PREFIX = "service:"
# Only services that read are ever called on their own: a name must start
# with one of these, so e.g. clearEnergyData or set* never are.
_NBU_READ_SERVICE_PREFIXES = ("get", "query", "read")
_NBU_ENERGY_SERVICE_WORDS = ("energy", "power", "usage", "electric")
_NBU_MAX_ENERGY_SERVICES = 4
# get_energy_usage / get_emeter_data fields that make an answer a reading.
_NBU_ENERGY_FIELDS = (
    "current_power",
    "today_energy",
    "month_energy",
    "power_mw",
    "energy_wh",
)

# Device types served by the Tapo cloud rather than the Kasa cloud. The
# Kasa cloud lists these too, but reports them offline (status 0) because
# they never connect to its relay.
TAPO_FAMILY_TYPE_PREFIXES = ("SMART.TAPO", "SMART.IPCAMERA")

_CA_CHAIN = Path(__file__).parent / "certs" / "tplink-ca-chain.pem"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

# How long to hold off password logins after a lock that did not say.
DEFAULT_LOCKED_MINUTES = 30


class TPLinkCloudError(Exception):
    """Base error for cloud API failures."""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class TPLinkAuthError(TPLinkCloudError):
    """Wrong credentials or locked account."""


class TPLinkMFARequiredError(TPLinkCloudError):
    """Login requires a multi-factor verification code."""

    def __init__(
        self,
        message: str,
        mfa_type: str | None = None,
        mfa_process_id: str | None = None,
    ) -> None:
        super().__init__(message, error_code=ERR_MFA_REQUIRED)
        self.mfa_type = mfa_type
        self.mfa_process_id = mfa_process_id


class TPLinkTokenExpiredError(TPLinkCloudError):
    """Auth or refresh token has expired."""


class TPLinkAccountLockedError(TPLinkCloudError):
    """TP-Link refuses password logins for a while after failed attempts."""

    def __init__(self, message: str, locked_minutes: int | None = None) -> None:
        super().__init__(message, error_code=ERR_LOGIN_LOCKED)
        self.locked_minutes = locked_minutes


class TPLinkUnsupportedRequestError(TPLinkCloudError):
    """The cloud does not serve this request shape (unknown method/parameter)."""


class TPLinkDeviceOfflineError(TPLinkCloudError):
    """The cloud has no connection to the device."""


class TPLinkCommandNotAllowedError(TPLinkCloudError):
    """The IoT cloud does not allow this method for the device's model."""


def is_tapo_family(device: dict[str, Any]) -> bool:
    """Whether a device-list entry belongs on the Tapo cloud."""
    device_type = (device.get("deviceType") or "").upper()
    return device_type.startswith(TAPO_FAMILY_TYPE_PREFIXES)


def uses_nbu_cloud(device: dict[str, Any]) -> bool:
    """Whether a device-list entry is on TP-Link's newer IoT platform."""
    platform = device.get("accessPlatform")
    return isinstance(platform, str) and platform.upper() == ACCESS_PLATFORM_IOT


def nbu_url_for_region(region: Any) -> str | None:
    """IoT-cloud server for a device-list deviceRegion such as "eu-west-1".

    The hosts follow the region: eu-west-1 -> euw1, us-east-1 -> use1,
    ap-southeast-1 -> aps1. Only a fallback for when the account's
    server cannot be looked up.
    """
    if not isinstance(region, str):
        return None
    parts = region.lower().split("-")
    if (
        len(parts) != 3
        or not parts[0].isalpha()
        or not parts[1].isalpha()
        or not parts[2].isdigit()
    ):
        return None
    code = f"{parts[0]}{parts[1][0]}{parts[2]}"
    return f"https://{code}-app-server.iot.i.tplinknbu.com"


def is_trusted_nbu_url(url: Any) -> bool:
    """Whether the Tapo token may be sent to this IoT-cloud server."""
    if not isinstance(url, str):
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == domain or host.endswith(f".{domain}")
        for domain in _NBU_TRUSTED_DOMAINS
    )


def _locked_minutes(result: Any) -> int | None:
    """result.lockedMinutes of a locked-account answer, if it has one."""
    if not isinstance(result, dict):
        return None
    value = result.get("lockedMinutes")
    if isinstance(value, bool):
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def _account_locked_error(result: Any) -> TPLinkAccountLockedError:
    minutes = _locked_minutes(result)
    wait = f"for {minutes} minutes" if minutes else "for a while"
    return TPLinkAccountLockedError(
        f"TP-Link locked the account {wait} after too many failed sign-ins "
        f"({ERR_LOGIN_LOCKED})",
        locked_minutes=minutes,
    )


def _raise_for_error(envelope: dict[str, Any], action: str) -> None:
    """Raise the matching error for a non-zero cloud error_code."""
    error_code = envelope.get("error_code")
    if error_code == 0:
        return
    if error_code == ERR_LOGIN_LOCKED:
        raise _account_locked_error(envelope.get("result"))
    message = f"{action} failed: {envelope.get('msg') or 'error'} ({error_code})"
    if error_code in _TOKEN_ERRORS:
        raise TPLinkTokenExpiredError(message, error_code=error_code)
    if error_code in _UNSUPPORTED_REQUEST_ERRORS:
        raise TPLinkUnsupportedRequestError(message, error_code=error_code)
    if error_code == ERR_DEVICE_OFFLINE:
        raise TPLinkDeviceOfflineError(message, error_code=error_code)
    raise TPLinkCloudError(message, error_code=error_code)


def _inner_error_code(result: dict[str, Any]) -> int | None:
    """errorCode nested in a result (an int, or a string such as "-20677")."""
    value = result.get("errorCode")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ordered(modes: tuple[str, ...], preferred: str | None) -> list[str]:
    """Modes with the one known to work first."""
    ordered = list(modes)
    if preferred in ordered:
        ordered.remove(preferred)
        ordered.insert(0, preferred)
    return ordered


def build_ssl_context() -> ssl.SSLContext:
    """Build an SSL context trusting both public CAs and TP-Link's private CA.

    The n-*.tplinkcloud.com V2 endpoints present certificates issued by
    TP-Link's own CA, which is not in the system trust store. Blocking —
    call from an executor.
    """
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(_CA_CHAIN))
    return context


def _signing_headers(
    body_json: str, url_path: str, access_key: str, secret_key: str
) -> dict[str, str]:
    """Compute Content-MD5 and X-Authorization headers for a V2 request."""
    content_md5 = base64.b64encode(hashlib.md5(body_json.encode()).digest()).decode()
    nonce = str(uuid.uuid4())
    sig_string = f"{content_md5}\n{SIGNING_TIMESTAMP}\n{nonce}\n{url_path}"
    signature = hmac.new(
        secret_key.encode(), sig_string.encode(), hashlib.sha1
    ).hexdigest()
    return {
        "Content-MD5": content_md5,
        "X-Authorization": (
            f"Timestamp={SIGNING_TIMESTAMP}, Nonce={nonce}, "
            f"AccessKey={access_key}, Signature={signature}"
        ),
    }


class TPLinkCloud:
    """Client for one of the two TP-Link clouds ("kasa" or "tapo")."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_context: ssl.SSLContext,
        cloud_type: str,
        term_id: str,
    ) -> None:
        self._session = session
        self._ssl = ssl_context
        self.cloud_type = cloud_type
        self._term_id = term_id

        if cloud_type == "tapo":
            self._access_key = TAPO_ACCESS_KEY
            self._secret_key = TAPO_SECRET_KEY
            self._app_type = TAPO_APP_TYPE
            self._default_host = TAPO_HOST
        else:
            self._access_key = KASA_ACCESS_KEY
            self._secret_key = KASA_SECRET_KEY
            self._app_type = KASA_APP_TYPE
            self._default_host = KASA_HOST
        self.host = self._default_host

        self.token: str | None = None
        self.refresh_token: str | None = None
        # Set when a login answered with an MFA process instead of a token
        # (the Tapo cloud does this for terminals it has not seen before).
        self.mfa_process_id: str | None = None
        # Request shapes this cloud accepted (Tapo only).
        self.device_list_mode: str | None = None
        self.passthrough_mode: str | None = None
        # The account's IoT-cloud server (Tapo only), once looked up.
        self.nbu_url: str | None = None

        self._query_params = {
            "appName": self._app_type,
            "appVer": APP_VER,
            "netType": "wifi",
            "termID": term_id,
            "ospf": "Android 14",
            "brand": "TPLINK",
            "locale": "en_US",
            "model": "Pixel",
            "termName": "Pixel",
            "termMeta": "Pixel",
        }
        self._headers = {
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; Pixel Build/UP1A)",
            "Content-Type": "application/json;charset=UTF-8",
        }

    async def _post(
        self,
        base_url: str,
        url_path: str,
        body: dict[str, Any],
        with_token: bool = True,
    ) -> dict[str, Any]:
        """POST a signed request and return the parsed JSON envelope."""
        body_json = json.dumps(body)
        params = dict(self._query_params)
        if with_token and self.token:
            params["token"] = self.token
        headers = {
            **self._headers,
            **_signing_headers(body_json, url_path, self._access_key, self._secret_key),
        }
        url = base_url if url_path == "/" else f"{base_url}{url_path}"
        try:
            async with self._session.post(
                url,
                data=body_json,
                params=params,
                headers=headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status in _UNSUPPORTED_HTTP_STATUSES:
                    raise TPLinkUnsupportedRequestError(
                        f"HTTP {response.status} from {url_path}: {response.reason}"
                    )
                if response.status != 200:
                    raise TPLinkCloudError(
                        f"HTTP {response.status} from {url_path}: {response.reason}"
                    )
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise TPLinkCloudError(f"Connection error calling {url_path}: {err}") from err

    async def _get_regional_url(self, username: str) -> str:
        # Asked of the global endpoint, like the apps do: self.host may
        # already be a (possibly stale) regional server.
        body = {"appType": self._app_type, "cloudUserName": username}
        envelope = await self._post(
            self._default_host, PATH_ACCOUNT_STATUS, body, with_token=False
        )
        if envelope.get("error_code") != 0:
            return self.host
        result = envelope.get("result") or {}
        if self.cloud_type == "tapo" and result.get("appServerUrlV2"):
            # The current Tapo app talks to the V2 server; the legacy
            # appServerUrl does not serve every /api/v2 path.
            return result["appServerUrlV2"]
        return result.get("appServerUrl") or self.host

    async def async_lookup_host(self, username: str) -> str:
        """Return the regional app server the cloud assigns to this account."""
        return await self._get_regional_url(username)

    async def async_login(self, username: str, password: str) -> None:
        """Log in with account credentials.

        Raises TPLinkMFARequiredError when the account needs a
        verification code; complete the login with async_verify_mfa().
        """
        self.host = await self._get_regional_url(username)
        body = {
            "appType": self._app_type,
            "appVersion": APP_VER,
            "cloudPassword": password,
            "cloudUserName": username,
            "platform": "Android",
            "refreshTokenNeeded": True,
            "supportBindAccount": False,
            "terminalUUID": self._term_id,
            "terminalName": "Home Assistant",
            "terminalMeta": "Home Assistant",
        }
        envelope = await self._post(self.host, PATH_LOGIN, body, with_token=False)
        self._handle_login_result(envelope)

    async def async_send_mfa_code(self, username: str, password: str) -> None:
        """Ask TP-Link to email the code for a pending terminal-MFA process.

        This is what the Tapo app does for a login that answered with an
        MFA process id. The login itself may already have emailed a code,
        so callers should treat a failure here as non-fatal.
        """
        if not self.mfa_process_id:
            return
        body = {
            "appType": self._app_type,
            "cloudUserName": username,
            "cloudPassword": password,
            "terminalUUID": self._term_id,
            "locale": "en_US",
        }
        envelope = await self._post(
            self.host, PATH_SEND_MFA_EMAIL, body, with_token=False
        )
        _raise_for_error(envelope, "Sending the verification code")

    async def async_verify_mfa(self, username: str, password: str, code: str) -> None:
        """Complete a login challenged with MFA.

        Two request shapes are known: the original checkMFACodeAndLogin
        body (password + terminal id) and the Tapo app's terminal-MFA body
        (process id, binding this terminal so it is not asked again). With
        a process id, both are sent together first; the separate shapes
        are only tried if the cloud reports a missing/unknown parameter,
        so a wrong code never spends more than one attempt.
        """
        legacy: dict[str, Any] = {
            "appType": self._app_type,
            "cloudPassword": password,
            "cloudUserName": username,
            "code": code,
            "terminalUUID": self._term_id,
        }
        bodies = [legacy]
        if self.mfa_process_id:
            terminal: dict[str, Any] = {
                "appType": self._app_type,
                "cloudUserName": username,
                "code": code,
                "mfaProcessId": self.mfa_process_id,
                "mfaType": 1,
                "terminalBindEnabled": True,
                "supportBindAccount": False,
            }
            bodies = [{**legacy, **terminal}, legacy, terminal]

        failures: list[str] = []
        for body in bodies:
            envelope = await self._post(
                self.host, PATH_MFA_LOGIN, body, with_token=False
            )
            error_code = envelope.get("error_code")
            result = envelope.get("result") or {}
            inner_code = _inner_error_code(result)
            if error_code == 0 and result.get("token"):
                self.mfa_process_id = None
                self._store_tokens(result)
                return
            code_seen = error_code if error_code != 0 else inner_code
            message = (
                envelope.get("msg")
                or result.get("errorMsg")
                or "MFA verification failed"
            )
            if code_seen in _UNSUPPORTED_REQUEST_ERRORS:
                failures.append(f"{message} ({code_seen})")
                continue
            if code_seen == ERR_LOGIN_LOCKED:
                raise _account_locked_error(result)
            if code_seen:
                raise TPLinkAuthError(f"{message} ({code_seen})", error_code=code_seen)
            raise TPLinkCloudError(
                f"MFA verification returned no token (fields {sorted(result)})"
            )
        raise TPLinkCloudError(
            "TP-Link rejected every verification request: " + "; ".join(failures)
        )

    def _handle_login_result(self, envelope: dict[str, Any]) -> None:
        error_code = envelope.get("error_code")
        result = envelope.get("result") or {}
        _LOGGER.debug(
            "%s cloud login answered error_code %s with fields %s",
            self.cloud_type,
            error_code,
            sorted(result),
        )
        if error_code == 0:
            if result.get("token"):
                self.mfa_process_id = None
                self._store_tokens(result)
                return
            # The login can succeed on the outside and fail inside the
            # result: {"errorCode": "-20677", "errorMsg": ..., "MFAProcessId":
            # ...} with no token. Taking that as success left the token
            # empty, and every later request was answered with -20104
            # "Parameter doesn't exist" (Tapo #1).
            inner_code = _inner_error_code(result)
            message = result.get("errorMsg") or envelope.get("msg")
            if inner_code == ERR_LOGIN_LOCKED:
                raise _account_locked_error(result)
            if inner_code in (ERR_WRONG_CREDENTIALS, ERR_ACCOUNT_LOCKED):
                raise TPLinkAuthError(
                    f"{message or 'Authentication failed'} ({inner_code})",
                    error_code=inner_code,
                )
            process_id = result.get("mfaProcessId") or result.get("MFAProcessId")
            if process_id or inner_code == ERR_MFA_REQUIRED:
                self.mfa_process_id = process_id
                raise TPLinkMFARequiredError(
                    f"{self.cloud_type} cloud needs an emailed verification code",
                    mfa_type=result.get("mfaType"),
                    mfa_process_id=process_id,
                )
            if inner_code:
                raise TPLinkCloudError(
                    f"{self.cloud_type} cloud login failed: "
                    f"{message or 'error'} ({inner_code})",
                    error_code=inner_code,
                )
            raise TPLinkCloudError(
                f"{self.cloud_type} cloud login returned no token "
                f"(fields {sorted(result)})"
            )
        if error_code == ERR_LOGIN_LOCKED:
            raise _account_locked_error(result)
        if error_code == ERR_MFA_REQUIRED:
            self.mfa_process_id = result.get("mfaProcessId") or result.get(
                "MFAProcessId"
            )
            raise TPLinkMFARequiredError(
                "MFA verification required",
                mfa_type=result.get("mfaType"),
                mfa_process_id=self.mfa_process_id,
            )
        if error_code in (ERR_WRONG_CREDENTIALS, ERR_ACCOUNT_LOCKED):
            raise TPLinkAuthError(
                envelope.get("msg") or "Authentication failed", error_code=error_code
            )
        raise TPLinkCloudError(
            envelope.get("msg") or f"Login failed ({error_code})", error_code=error_code
        )

    def _store_tokens(self, result: dict[str, Any]) -> None:
        self.token = result.get("token")
        self.refresh_token = result.get("refreshToken") or self.refresh_token

    async def async_refresh_login(self) -> None:
        """Get a fresh auth token using the stored refresh token."""
        if not self.refresh_token:
            raise TPLinkTokenExpiredError("No refresh token available")
        body = {
            "appType": self._app_type,
            "refreshToken": self.refresh_token,
            "terminalUUID": self._term_id,
        }
        envelope = await self._post(self.host, PATH_REFRESH, body, with_token=False)
        error_code = envelope.get("error_code")
        if error_code == 0:
            self._store_tokens(envelope.get("result") or {})
            return
        if error_code == ERR_REFRESH_TOKEN_EXPIRED:
            self.refresh_token = None
            raise TPLinkTokenExpiredError(
                "Refresh token expired", error_code=error_code
            )
        raise TPLinkCloudError(
            envelope.get("msg") or f"Token refresh failed ({error_code})",
            error_code=error_code,
        )

    async def async_get_device_list(self) -> list[dict[str, Any]]:
        """Return the raw device list registered to this cloud."""
        if self.cloud_type != "tapo":
            return await self._async_get_legacy_device_list()

        failures: list[str] = []
        for mode in _ordered(_TAPO_DEVICE_LIST_MODES, self.device_list_mode):
            try:
                if mode == DEVICE_LIST_LEGACY:
                    devices = await self._async_get_legacy_device_list()
                elif mode == DEVICE_LIST_PAGED_BASIC:
                    devices = await self._async_get_paged_device_list(
                        TAPO_LIST_BASIC_DEVICE_TYPES
                    )
                else:
                    devices = await self._async_get_paged_device_list(
                        TAPO_LIST_DEVICE_TYPES
                    )
            except TPLinkUnsupportedRequestError as err:
                failures.append(f"{mode}: {err}")
                continue
            if mode != self.device_list_mode:
                _LOGGER.debug("Tapo cloud accepted the %s device-list request", mode)
                self.device_list_mode = mode
            return devices
        raise TPLinkUnsupportedRequestError(
            "Tapo cloud rejected every device-list request ("
            + "; ".join(failures)
            + ")"
        )

    async def _async_get_legacy_device_list(self) -> list[dict[str, Any]]:
        """Kasa-style V1 getDeviceList on the root path."""
        envelope = await self._post(self.host, "/", {"method": "getDeviceList"})
        _raise_for_error(envelope, "getDeviceList")
        return (envelope.get("result") or {}).get("deviceList") or []

    async def _async_get_paged_device_list(
        self, device_types: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        """The Tapo app's paged device list."""
        devices: list[dict[str, Any]] = []
        seen: set[str] = set()
        index = 0
        for _ in range(_MAX_DEVICE_LIST_PAGES):
            body = {
                "deviceTypeList": list(device_types),
                "index": index,
                "limit": DEVICE_LIST_PAGE_SIZE,
            }
            envelope = await self._post(self.host, PATH_TAPO_DEVICE_LIST, body)
            _raise_for_error(envelope, "getDeviceListByPage")
            result = envelope.get("result") or {}
            page = result.get("deviceList") or []
            new_devices = [
                device
                for device in page
                if device.get("deviceId") not in seen
            ]
            seen.update(device.get("deviceId") for device in new_devices)
            devices.extend(new_devices)
            index += len(page)
            total = result.get("totalNum")
            if (
                not new_devices
                or len(page) < DEVICE_LIST_PAGE_SIZE
                or (isinstance(total, int) and index >= total)
            ):
                break
        return devices

    async def async_passthrough(
        self, app_server_url: str, device_id: str, request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Relay a command to a device over its cloud connection."""
        if self.cloud_type != "tapo":
            body: dict[str, Any] = {
                "method": "passthrough",
                "params": {
                    "deviceId": device_id,
                    "requestData": json.dumps(request_data),
                },
            }
            envelope = await self._post(app_server_url, "/", body)
            return self._passthrough_result(envelope)

        failures: list[str] = []
        for mode in _ordered(_TAPO_PASSTHROUGH_MODES, self.passthrough_mode):
            try:
                if mode == PASSTHROUGH_V1_OBJECT:
                    body = {
                        "method": "passthrough",
                        "params": {"deviceId": device_id, "requestData": request_data},
                    }
                    envelope = await self._post(app_server_url, "/", body)
                else:
                    body = {
                        "deviceId": device_id,
                        "requestData": request_data
                        if mode == PASSTHROUGH_V2_OBJECT
                        else json.dumps(request_data),
                    }
                    envelope = await self._post(
                        app_server_url, PATH_TAPO_PASSTHROUGH, body
                    )
                result = self._passthrough_result(envelope)
            except TPLinkUnsupportedRequestError as err:
                failures.append(f"{mode}: {err}")
                continue
            if mode != self.passthrough_mode:
                _LOGGER.debug("Tapo cloud accepted the %s passthrough request", mode)
                self.passthrough_mode = mode
            return result
        raise TPLinkUnsupportedRequestError(
            "Tapo cloud rejected every passthrough request ("
            + "; ".join(failures)
            + ")"
        )

    @staticmethod
    def _passthrough_result(envelope: dict[str, Any]) -> dict[str, Any] | None:
        _raise_for_error(envelope, "passthrough")
        response_data = (envelope.get("result") or {}).get("responseData")
        if isinstance(response_data, str):
            response_data = json.loads(response_data)
        if (
            isinstance(response_data, dict)
            and response_data.get("error_code") == ERR_DEVICE_MALFORMED_REQUEST
        ):
            raise TPLinkUnsupportedRequestError(
                "Device could not parse the relayed request "
                f"({ERR_DEVICE_MALFORMED_REQUEST})",
                error_code=ERR_DEVICE_MALFORMED_REQUEST,
            )
        return response_data

    # ---- TP-Link's IoT ("NBU") cloud -------------------------------------

    async def async_get_nbu_url(self) -> str | None:
        """The account's IoT-cloud server, as the Tapo app looks it up.

        Returns None when the cloud names no server, or one the token
        must not be sent to.
        """
        if self.nbu_url:
            return self.nbu_url
        envelope = await self._post(
            self.host, PATH_APP_SERVICE_URL, {"serviceIds": [NBU_SERVICE_ID]}
        )
        _raise_for_error(envelope, "getAppServiceUrl")
        result = envelope.get("result") or {}
        url = (result.get("serviceUrls") or {}).get(NBU_SERVICE_ID)
        if not url:
            return None
        if not is_trusted_nbu_url(url):
            _LOGGER.warning(
                "Ignoring the IoT cloud server TP-Link named, it is not on a "
                "TP-Link domain over https"
            )
            return None
        self.nbu_url = url.rstrip("/")
        return self.nbu_url

    async def async_nbu_passthrough(
        self,
        nbu_url: str,
        device_id: str,
        request_data: dict[str, Any],
        wrapped: bool = True,
    ) -> dict[str, Any] | None:
        """Relay a SMART request to a device over the IoT cloud.

        By default the request travels inside a multipleRequest, as the
        Tapo app sends camera requests; wrapped=False sends it as is. The
        device's own answer to it ({"method", "error_code", "result"}) is
        returned.
        """
        if "method" not in request_data:
            raise TPLinkUnsupportedRequestError(
                "The IoT cloud only relays SMART-protocol requests"
            )
        relayed = (
            {"method": "multipleRequest", "params": {"requests": [request_data]}}
            if wrapped
            else request_data
        )
        body = {
            "serviceId": NBU_PASSTHROUGH_SERVICE,
            "inputParams": {"requestData": relayed},
        }
        path = NBU_PATH_SERVICES_SYNC.format(thing=quote(device_id, safe=""))
        envelope = await self._nbu_request("POST", nbu_url, path, body)
        return self._nbu_passthrough_result(envelope)

    async def async_nbu_things(self, nbu_url: str) -> list[dict[str, Any]]:
        """The things (devices) the IoT cloud has for the account."""
        envelope = await self._nbu_request(
            "GET", nbu_url, NBU_PATH_THINGS, params={"page": "0"}
        )
        for key in ("data", "things", "list"):
            things = envelope.get(key)
            if isinstance(things, list):
                return [thing for thing in things if isinstance(thing, dict)]
        return []

    async def async_nbu_shadow(self, nbu_url: str, device_id: str) -> dict[str, Any]:
        """A device's shadow: {"state": {"reported": ..., "desired": ...}, "version"}."""
        envelope = await self._nbu_request(
            "GET", nbu_url, NBU_PATH_SHADOWS, params={"thingNames": device_id}
        )
        shadows = envelope.get("shadows")
        if isinstance(shadows, list):
            for shadow in shadows:
                if isinstance(shadow, dict) and shadow.get("thingName") in (
                    device_id,
                    None,
                ):
                    return shadow
        raise TPLinkCloudError(
            f"IoT cloud returned no shadow for the device (fields {sorted(envelope)})"
        )

    async def async_nbu_set_shadow(
        self, nbu_url: str, device_id: str, desired: dict[str, Any]
    ) -> None:
        """Ask for a new device state, as the Tapo app does.

        Each write carries the shadow's version + 1; a stale version is
        answered with the current one, and the write is repeated once.
        """
        shadow = await self.async_nbu_shadow(nbu_url, device_id)
        version = shadow.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise TPLinkCloudError("IoT cloud shadow has no version")
        path = NBU_PATH_THING_SHADOW.format(thing=quote(device_id, safe=""))
        for _ in range(2):
            answer = await self._nbu_request(
                "PATCH",
                nbu_url,
                path,
                {"state": {"desired": desired}, "version": version + 1},
            )
            code = answer.get("code")
            if code in (None, 0):
                return
            current = (answer.get("data") or {}).get("curVersion")
            if code == NBU_VERSION_CONFLICT and isinstance(current, int):
                version = current
                continue
            raise TPLinkCloudError(
                f"IoT cloud refused the new state: {answer.get('message') or code}"
            )
        raise TPLinkCloudError("IoT cloud kept answering with a newer shadow version")

    async def async_nbu_thing_model(self, nbu_url: str, model_id: str) -> dict[str, Any]:
        """A thing model: the properties and services of a device model."""
        path = NBU_PATH_THING_MODEL.format(model=quote(str(model_id), safe=""))
        return await self._nbu_request("GET", nbu_url, path)

    async def async_nbu_service(
        self,
        nbu_url: str,
        device_id: str,
        service_id: str,
        input_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call one of the device model's own services and wait for it."""
        path = NBU_PATH_SERVICES_SYNC.format(thing=quote(device_id, safe=""))
        envelope = await self._nbu_request(
            "POST",
            nbu_url,
            path,
            {"serviceId": service_id, "inputParams": input_params or {}},
        )
        output = envelope.get("outputParams")
        return output if isinstance(output, dict) else envelope

    async def async_nbu_usage(self, nbu_url: str, device_id: str) -> dict[str, Any]:
        """Energy usage, read from the device: get_energy_usage's fields."""
        path = NBU_PATH_USAGE.format(thing=quote(device_id, safe=""))
        envelope = await self._nbu_request("GET", nbu_url, path)
        usage = envelope.get("energy_usage")
        return usage if isinstance(usage, dict) else envelope

    async def _nbu_request(
        self,
        method: str,
        nbu_url: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Call the IoT cloud and return the parsed JSON answer."""
        if not is_trusted_nbu_url(nbu_url):
            raise TPLinkCloudError("IoT cloud server is not on a TP-Link domain")
        if not self.token:
            raise TPLinkTokenExpiredError("Not logged in to the Tapo cloud")
        headers = {
            **self._headers,
            "Authorization": f"ut|{self.token}",
            "app-cid": f"app:{self._app_type}:{self._term_id}",
        }
        try:
            async with self._session.request(
                method,
                nbu_url.rstrip("/") + path,
                data=json.dumps(body) if body is not None else None,
                params=params,
                headers=headers,
                ssl=self._ssl,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                try:
                    answer = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    answer = None
        except (TimeoutError, aiohttp.ClientError) as err:
            raise TPLinkCloudError(
                f"Connection error calling the IoT cloud: {err}"
            ) from err

        if isinstance(answer, list):
            answer = {"data": answer}
        elif not isinstance(answer, dict):
            answer = {}
        if status in _TOKEN_HTTP_STATUSES:
            raise TPLinkTokenExpiredError(
                f"IoT cloud refused the token (HTTP {status})"
            )
        if status in _UNSUPPORTED_HTTP_STATUSES:
            raise TPLinkUnsupportedRequestError(
                f"IoT cloud does not serve this request (HTTP {status})"
            )
        message = str(answer.get("msg") or answer.get("message") or "")
        if status == 400 and NBU_SCHEMA_REJECTED in message:
            raise TPLinkCommandNotAllowedError(
                f"IoT cloud does not allow this request for the device's model "
                f"({NBU_SCHEMA_REJECTED})"
            )
        if status in _NBU_DEVICE_TIMEOUT_STATUSES:
            raise TPLinkDeviceOfflineError(
                f"The device did not answer through the IoT cloud (HTTP {status})"
            )
        error_code = answer.get("error_code")
        if error_code is None:
            error_code = _inner_error_code(answer)
        if isinstance(error_code, int) and error_code != 0:
            _raise_for_error(
                {
                    "error_code": error_code,
                    "msg": answer.get("msg") or answer.get("message"),
                },
                "IoT cloud request",
            )
        if status != 200:
            raise TPLinkCloudError(
                f"IoT cloud answered HTTP {status}: {message or 'error'}"
            )
        return answer

    @staticmethod
    def _nbu_passthrough_result(envelope: dict[str, Any]) -> dict[str, Any] | None:
        output = envelope.get("outputParams")
        if not isinstance(output, dict):
            raise TPLinkCloudError(
                f"IoT cloud answered without outputParams (fields {sorted(envelope)})"
            )
        response_data = output.get("responseData")
        if isinstance(response_data, str):
            try:
                response_data = json.loads(response_data)
            except ValueError as err:
                raise TPLinkCloudError(
                    "IoT cloud answered with unreadable responseData"
                ) from err
        if not isinstance(response_data, dict):
            raise TPLinkCloudError("IoT cloud answered without responseData")
        error_code = response_data.get("error_code", 0)
        if error_code == ERR_DEVICE_MALFORMED_REQUEST:
            raise TPLinkUnsupportedRequestError(
                "Device could not parse the relayed request "
                f"({ERR_DEVICE_MALFORMED_REQUEST})",
                error_code=ERR_DEVICE_MALFORMED_REQUEST,
            )
        if error_code != 0:
            # The device refused the whole multipleRequest; smart_result()
            # turns this into a device error.
            return response_data
        responses = (response_data.get("result") or {}).get("responses")
        if isinstance(responses, list) and responses and isinstance(responses[0], dict):
            return responses[0]
        # Answered without the multipleRequest wrapper.
        return response_data


class TPLinkCloudBridge:
    """Manages both clouds for one TP-Link account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_context: ssl.SSLContext,
        username: str,
        password: str,
        term_id: str,
    ) -> None:
        self.username = username
        self._password = password
        self.kasa = TPLinkCloud(session, ssl_context, "kasa", term_id)
        self.tapo = TPLinkCloud(session, ssl_context, "tapo", term_id)
        self._lock = asyncio.Lock()
        # Cloud that last answered a request, per device id.
        self._device_routes: dict[str, str] = {}
        self._tapo_host_checked = False
        self._tapo_list_error: str | None = None
        # The IoT-cloud server is looked up once per session.
        self._nbu_lookup_done = False
        self._nbu_lookup_error: str | None = None
        # time.monotonic() until which TP-Link refuses password logins.
        self._locked_until: float | None = None
        # Field names (never values) seen in IoT-cloud answers, for
        # diagnostics: these answers are not documented anywhere.
        self._nbu_fields: dict[str, list[str]] = {}
        self._nbu_status_error: str | None = None
        # Last failure per IoT-cloud request kind, for diagnostics.
        self._nbu_errors: dict[str, str] = {}
        # Per device: the energy source that answered, and the ones the
        # IoT cloud refused for good.
        self._nbu_energy_mode: dict[str, str] = {}
        self._nbu_energy_refused: dict[str, set[str]] = {}
        # time.monotonic() before which an energy source is not asked, per
        # (device, source).
        self._nbu_retry_at: dict[tuple[str, str], float] = {}
        # Thing-model summaries by model id (names only), and model ids
        # that could not be read this session.
        self._nbu_models: dict[str, dict[str, Any]] = {}
        self._nbu_model_failed: set[str] = set()

    def cloud_for(self, cloud_type: str) -> TPLinkCloud:
        return self.tapo if cloud_type == "tapo" else self.kasa

    async def _async_ensure_login(self, cloud: TPLinkCloud) -> None:
        """Make sure a cloud has a usable token (refresh first, then password).

        While TP-Link has the account locked, no password login is sent:
        every refused attempt can extend the lock.
        """
        if cloud.token:
            return
        if cloud.refresh_token:
            try:
                await cloud.async_refresh_login()
                return
            except TPLinkTokenExpiredError:
                _LOGGER.debug(
                    "%s refresh token expired, falling back to password login",
                    cloud.cloud_type,
                )
        self._raise_if_locked()
        try:
            await cloud.async_login(self.username, self._password)
        except TPLinkAccountLockedError as err:
            # Both clouds sign in to the same TP-Link account.
            minutes = err.locked_minutes or DEFAULT_LOCKED_MINUTES
            self._locked_until = time.monotonic() + minutes * 60
            raise

    def _raise_if_locked(self) -> None:
        if self._locked_until is None:
            return
        remaining = self._locked_until - time.monotonic()
        if remaining <= 0:
            self._locked_until = None
            return
        minutes = max(1, math.ceil(remaining / 60))
        raise TPLinkAccountLockedError(
            "TP-Link has the account locked after too many failed sign-ins; "
            f"not signing in again for {minutes} more minutes ({ERR_LOGIN_LOCKED})",
            locked_minutes=minutes,
        )

    async def _async_call(self, cloud: TPLinkCloud, coro_factory):
        """Run a cloud call, transparently re-authenticating once on expiry."""
        async with self._lock:
            await self._async_ensure_login(cloud)
        try:
            return await coro_factory()
        except TPLinkTokenExpiredError:
            async with self._lock:
                cloud.token = None
                await self._async_ensure_login(cloud)
            return await coro_factory()

    async def _async_get_tapo_device_list(self) -> list[dict[str, Any]]:
        """Tapo device list, moving off a stale stored app server once.

        Entries set up before appServerUrlV2 was preferred keep the legacy
        Tapo host in their config data; if that host serves no device list,
        ask the cloud which server the account belongs on and retry there.
        """
        try:
            return await self._async_call(self.tapo, self.tapo.async_get_device_list)
        except TPLinkUnsupportedRequestError:
            if self._tapo_host_checked:
                raise
            self._tapo_host_checked = True
            old_host = self.tapo.host
            try:
                new_host = await self.tapo.async_lookup_host(self.username)
            except TPLinkCloudError:
                new_host = old_host
            if not new_host or new_host == old_host:
                raise
            _LOGGER.debug("Retrying the Tapo device list on the account's V2 server")
            self.tapo.host = new_host
            try:
                return await self._async_call(
                    self.tapo, self.tapo.async_get_device_list
                )
            except TPLinkCloudError:
                self.tapo.host = old_host
                raise

    async def async_get_devices(self) -> list[dict[str, Any]]:
        """Merged device list from both clouds.

        Each device dict gains a "cloud_type" key. A device listed by both
        clouds keeps the entry of the cloud it is actually connected to:
        the Kasa cloud lists Tapo devices too, but always as offline.
        """
        kasa_devices: list[dict[str, Any]] = []
        tapo_devices: list[dict[str, Any]] = []
        try:
            kasa_devices = await self._async_call(
                self.kasa, lambda: self.kasa.async_get_device_list()
            )
        except (TPLinkAuthError, TPLinkMFARequiredError, TPLinkAccountLockedError):
            raise
        except TPLinkCloudError as err:
            _LOGGER.warning("Kasa cloud device list failed: %s", err)

        try:
            tapo_devices = await self._async_get_tapo_device_list()
        except TPLinkMFARequiredError:
            # The account does use the Tapo cloud, which wants a code:
            # surface it (re-authentication) instead of hiding Tapo devices.
            raise
        except TPLinkAccountLockedError:
            if not kasa_devices:
                raise
            _LOGGER.debug("Tapo cloud login refused while the account is locked")
        except TPLinkAuthError:
            # The Tapo cloud rejects accounts that have never used the Tapo
            # app; that must not break Kasa-only setups.
            if not kasa_devices:
                raise
            _LOGGER.debug("Tapo cloud login rejected; continuing with Kasa only")
        except TPLinkCloudError as err:
            message = str(err)
            if message != self._tapo_list_error:
                _LOGGER.warning(
                    "Tapo cloud device list failed: %s. Tapo devices listed by "
                    "the Kasa cloud are still tried through the Tapo cloud",
                    message,
                )
            else:
                _LOGGER.debug("Tapo cloud device list failed: %s", message)
            self._tapo_list_error = message
        else:
            self._tapo_list_error = None

        devices = _merge_device_lists(kasa_devices, tapo_devices)
        await self._async_apply_nbu_status(devices)
        return devices

    async def _async_apply_nbu_status(self, devices: list[dict[str, Any]]) -> None:
        """Take IoT-platform devices' online status from the IoT cloud.

        Both V2 clouds list these devices with status 0 whether or not
        they are connected; the IoT cloud's own thing list knows.
        """
        nbu_devices = [device for device in devices if uses_nbu_cloud(device)]
        if not nbu_devices:
            return

        async def things() -> list[dict[str, Any]]:
            nbu_url = await self._async_nbu_url(nbu_devices[0])
            return await self.tapo.async_nbu_things(nbu_url)

        try:
            listed = await self._async_call(self.tapo, things)
        except TPLinkCloudError as err:
            if str(err) != self._nbu_status_error:
                _LOGGER.debug("IoT cloud thing list failed: %s", err)
            self._nbu_status_error = str(err)
            return
        self._nbu_status_error = None
        if listed:
            self._nbu_fields["thing"] = sorted(listed[0])
        statuses: dict[str, bool] = {}
        models: dict[str, str] = {}
        for thing in listed:
            name = thing.get("thingName") or thing.get("deviceId")
            if not isinstance(name, str):
                continue
            online = _nbu_thing_online(thing)
            if online is not None:
                statuses[name] = online
            model_id = thing.get("thingModelId")
            if isinstance(model_id, (str, int)) and not isinstance(model_id, bool):
                models[name] = str(model_id)
        for device in nbu_devices:
            online = statuses.get(device.get("deviceId"))
            if online is not None:
                device[NBU_ONLINE_KEY] = online
                device["status"] = _STATUS_ONLINE if online else 0
            model_id = models.get(device.get("deviceId"))
            if model_id:
                device[NBU_MODEL_KEY] = model_id

    def _routes(self, device: dict[str, Any]) -> list[str]:
        """Clouds to try for a device, best first."""
        if uses_nbu_cloud(device):
            # Neither V2 cloud relays to these: both answer -20571 "Device
            # is offline" for every request, whatever its shape.
            return [ROUTE_NBU]
        primary = device.get("cloud_type") or "kasa"
        routes = [primary]
        if primary != "tapo" and is_tapo_family(device):
            # Only listed by the Kasa cloud (e.g. the Tapo device list
            # failed): the Tapo cloud is where the device is connected,
            # unless the Kasa cloud says otherwise.
            if device.get("status") == _STATUS_ONLINE:
                routes.append("tapo")
            else:
                routes.insert(0, "tapo")
        known = self._device_routes.get(device.get("deviceId", ""))
        if known in routes:
            routes.remove(known)
            routes.insert(0, known)
        return routes

    def _server_url(self, device: dict[str, Any], cloud: TPLinkCloud) -> str:
        """App server to relay a device's passthrough through."""
        listed_by = device.get("cloud_type") or "kasa"
        if cloud.cloud_type == "tapo":
            if device.get("appServerUrlV2"):
                return device["appServerUrlV2"]
            if listed_by == "tapo" and device.get("appServerUrl"):
                return device["appServerUrl"]
            return cloud.host
        if listed_by == "kasa" and device.get("appServerUrl"):
            return device["appServerUrl"]
        return cloud.host

    async def async_device_request(
        self, device: dict[str, Any], request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Send a passthrough command to a device from the merged list."""
        device_id = device["deviceId"]
        routes = self._routes(device)
        errors: list[tuple[str, TPLinkCloudError]] = []
        for cloud_type in routes:
            try:
                if cloud_type == ROUTE_NBU:
                    response = await self._async_call(
                        self.tapo,
                        lambda: self._async_nbu_request(device, request_data),
                    )
                else:
                    cloud = self.cloud_for(cloud_type)
                    app_server_url = self._server_url(device, cloud)
                    response = await self._async_call(
                        cloud,
                        lambda cloud=cloud, url=app_server_url: cloud.async_passthrough(
                            url, device_id, request_data
                        ),
                    )
            except TPLinkCloudError as err:
                errors.append((cloud_type, err))
                continue
            if cloud_type == ROUTE_NBU and device_id not in self._device_routes:
                _LOGGER.debug(
                    "Reached a %s through TP-Link's IoT cloud",
                    device.get("deviceModel") or "device",
                )
            self._device_routes[device_id] = cloud_type
            return response

        if len(errors) == 1:
            raise errors[0][1]
        non_auth = [
            err
            for _, err in errors
            if not isinstance(err, (TPLinkAuthError, TPLinkMFARequiredError))
        ]
        if not non_auth:
            raise errors[0][1]
        error_class = (
            TPLinkDeviceOfflineError
            if all(isinstance(err, TPLinkDeviceOfflineError) for err in non_auth)
            else TPLinkCloudError
        )
        raise error_class(
            "; ".join(f"{cloud_type} cloud: {err}" for cloud_type, err in errors)
        ) from errors[-1][1]

    async def _async_nbu_request(
        self, device: dict[str, Any], request_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Answer a SMART request through the IoT cloud (logged in to Tapo).

        The IoT cloud only relays the methods a device model's schema
        allows, so state, switching and energy use its thing API as the
        Tapo app does: the device shadow and the usage endpoint. Anything
        else is tried as a passthrough.
        """
        nbu_url = await self._async_nbu_url(device)
        device_id = device["deviceId"]
        method = request_data.get("method")
        params = request_data.get("params") or {}

        if method == "get_device_info":
            if device.get(NBU_ONLINE_KEY) is False:
                # The shadow would only hold the last state it reported.
                raise TPLinkDeviceOfflineError("The IoT cloud lists the device offline")
            shadow = await self.tapo.async_nbu_shadow(nbu_url, device_id)
            reported = (shadow.get("state") or {}).get("reported")
            if not isinstance(reported, dict):
                raise TPLinkCloudError("IoT cloud shadow has no reported state")
            self._nbu_fields["shadow_reported"] = sorted(reported)
            info = dict(reported)
            if "on" in reported:
                info["device_on"] = bool(reported["on"])
            return {"error_code": 0, "result": info}

        if method == "get_energy_usage":
            return await self._async_nbu_energy(nbu_url, device, request_data)

        if method == "set_device_info" and isinstance(params, dict) and set(params) == {
            "device_on"
        }:
            await self.tapo.async_nbu_set_shadow(
                nbu_url, device_id, {"on": bool(params["device_on"])}
            )
            return {"error_code": 0, "result": {}}

        try:
            return await self.tapo.async_nbu_passthrough(
                nbu_url, device_id, request_data
            )
        except TPLinkCommandNotAllowedError as err:
            # A device-level "unknown method": callers stop asking for it.
            return {"error_code": SMART_ERR_UNKNOWN_METHOD, "msg": str(err)}

    async def _async_nbu_energy(
        self, nbu_url: str, device: dict[str, Any], request_data: dict[str, Any]
    ) -> dict[str, Any]:
        """get_energy_usage over the IoT cloud, from whichever source answers.

        The usage endpoint comes first; then the energy-reading services the
        device's thing model lists, then the passthrough (as is, then in a
        multipleRequest). A source the IoT cloud refuses for the model, or
        that answers without readings, is not asked again; one that timed
        out is asked again after NBU_USAGE_RETRY_AFTER.
        """
        device_id = device["deviceId"]
        model = await self._async_nbu_model(nbu_url, device)
        modes = (
            NBU_ENERGY_USAGE,
            *(
                NBU_ENERGY_SERVICE_PREFIX + service
                for service in nbu_energy_services(model or {})
            ),
            NBU_ENERGY_PASSTHROUGH,
            NBU_ENERGY_PASSTHROUGH_WRAPPED,
        )
        refused = self._nbu_energy_refused.setdefault(device_id, set())
        failures: list[str] = []
        for mode in _ordered(modes, self._nbu_energy_mode.get(device_id)):
            if mode in refused:
                continue
            wait = self._nbu_retry_at.get((device_id, mode), 0.0) - time.monotonic()
            if wait > 0:
                failures.append(
                    f"{mode}: timed out earlier, asking again in "
                    f"{max(1, math.ceil(wait / 60))} minutes"
                )
                continue
            try:
                if mode == NBU_ENERGY_USAGE:
                    usage = await self.tapo.async_nbu_usage(nbu_url, device_id)
                    self._nbu_fields["usage"] = _field_names(usage)
                    response: dict[str, Any] | None = {"error_code": 0, "result": usage}
                elif mode.startswith(NBU_ENERGY_SERVICE_PREFIX):
                    service = mode.removeprefix(NBU_ENERGY_SERVICE_PREFIX)
                    output = await self.tapo.async_nbu_service(
                        nbu_url, device_id, service
                    )
                    self._nbu_fields[mode] = _field_names(output)
                    usage = _energy_readings(output)
                    if usage is None:
                        raise TPLinkCommandNotAllowedError(
                            "answered without energy readings"
                        )
                    response = {"error_code": 0, "result": usage}
                else:
                    response = await self.tapo.async_nbu_passthrough(
                        nbu_url,
                        device_id,
                        request_data,
                        wrapped=mode == NBU_ENERGY_PASSTHROUGH_WRAPPED,
                    )
                    device_error = (response or {}).get("error_code", 0)
                    if device_error != 0:
                        raise TPLinkCommandNotAllowedError(
                            f"device answered error_code {device_error}"
                        )
            except TPLinkTokenExpiredError:
                raise
            except (TPLinkCommandNotAllowedError, TPLinkUnsupportedRequestError) as err:
                refused.add(mode)
                failures.append(f"{mode}: {err}")
                continue
            except TPLinkDeviceOfflineError as err:
                self._nbu_retry_at[(device_id, mode)] = (
                    time.monotonic() + NBU_USAGE_RETRY_AFTER
                )
                failures.append(f"{mode}: {err}")
                continue
            except TPLinkCloudError as err:
                failures.append(f"{mode}: {err}")
                continue
            if self._nbu_energy_mode.get(device_id) != mode:
                _LOGGER.debug("IoT cloud energy reading answered through %s", mode)
                self._nbu_energy_mode[device_id] = mode
            self._nbu_errors.pop("energy", None)
            self._nbu_retry_at.pop((device_id, mode), None)
            return response
        message = "; ".join(failures) or "every source was refused earlier"
        self._nbu_errors["energy"] = message
        _LOGGER.debug("IoT cloud energy reading failed: %s", message)
        if all(mode in refused for mode in modes):
            # Nothing left to ask: a device-level "unknown method".
            return {"error_code": SMART_ERR_UNKNOWN_METHOD, "msg": message}
        raise TPLinkCloudError(f"IoT cloud energy reading failed: {message}")

    async def _async_nbu_model(
        self, nbu_url: str, device: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Summary of the device's thing model, read once per session."""
        model_id = device.get(NBU_MODEL_KEY)
        if not model_id or model_id in self._nbu_model_failed:
            return None
        if model_id not in self._nbu_models:
            try:
                model = await self.tapo.async_nbu_thing_model(nbu_url, model_id)
            except TPLinkTokenExpiredError:
                raise
            except TPLinkCloudError as err:
                self._nbu_model_failed.add(model_id)
                self._nbu_errors["model"] = str(err)
                _LOGGER.debug("IoT cloud thing model could not be read: %s", err)
                return None
            summary = nbu_model_summary(model)
            self._nbu_models[model_id] = summary
            _LOGGER.debug(
                "IoT cloud thing model of a %s lists services %s",
                device.get("deviceModel") or "device",
                sorted(summary["services"]),
            )
        return self._nbu_models[model_id]

    async def _async_nbu_url(self, device: dict[str, Any]) -> str:
        """The IoT-cloud server: the account's, else the device region's."""
        if self.tapo.nbu_url:
            return self.tapo.nbu_url
        if not self._nbu_lookup_done:
            try:
                url = await self.tapo.async_get_nbu_url()
            except TPLinkTokenExpiredError:
                raise
            except TPLinkCloudError as err:
                url = None
                self._nbu_lookup_error = str(err)
                _LOGGER.debug("IoT cloud server lookup failed: %s", err)
            else:
                if not url:
                    self._nbu_lookup_error = "the Tapo cloud named no IoT server"
            self._nbu_lookup_done = True
            if url:
                return url
        fallback = nbu_url_for_region(device.get("deviceRegion"))
        if not fallback:
            raise TPLinkUnsupportedRequestError(
                "No IoT cloud server is known for this device"
            )
        return fallback

    def diagnostics(self) -> dict[str, Any]:
        """Which request shapes each cloud accepted (no identifiers)."""
        return {
            "kasa_logged_in": bool(self.kasa.token),
            "tapo_logged_in": bool(self.tapo.token),
            "tapo_device_list_mode": self.tapo.device_list_mode,
            "tapo_passthrough_mode": self.tapo.passthrough_mode,
            "tapo_device_list_error": self._tapo_list_error,
            "iot_cloud_server_known": bool(self.tapo.nbu_url),
            "iot_cloud_lookup_error": self._nbu_lookup_error,
            "iot_cloud_status_error": self._nbu_status_error,
            "iot_cloud_fields": dict(self._nbu_fields),
            "iot_cloud_errors": dict(self._nbu_errors),
            "iot_cloud_energy_sources": sorted(set(self._nbu_energy_mode.values())),
            "iot_cloud_models": {
                model_id: summary for model_id, summary in self._nbu_models.items()
            },
            "device_routes": sorted(self._device_routes.values()),
        }


def _field_names(value: Any, prefix: str = "", depth: int = 0) -> list[str]:
    """Field names (never values) of an answer, nested ones dotted."""
    if not isinstance(value, dict):
        return []
    names: list[str] = []
    for key in sorted(value, key=str):
        name = f"{prefix}{key}"
        names.append(name)
        if depth < 2:
            names.extend(_field_names(value[key], f"{name}.", depth + 1))
    return names


def _energy_readings(value: Any, depth: int = 0) -> dict[str, Any] | None:
    """The part of an answer holding get_energy_usage-style readings."""
    if not isinstance(value, dict):
        return None
    if any(key in value for key in _NBU_ENERGY_FIELDS):
        readings = dict(value)
        if "current_power" not in readings and "power_mw" in readings:
            readings["current_power"] = readings["power_mw"]
        return readings
    if depth < 2:
        for nested in value.values():
            found = _energy_readings(nested, depth + 1)
            if found is not None:
                return found
    return None


def _model_entry_name(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in ("identifier", "serviceId", "id", "name", "key"):
            value = entry.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _model_entries(entries: Any) -> list[tuple[str, Any]]:
    """(name, spec) pairs of a model list or mapping."""
    if isinstance(entries, dict):
        return [(str(name), spec) for name, spec in entries.items()]
    if isinstance(entries, list):
        return [
            (name, entry)
            for entry in entries
            if (name := _model_entry_name(entry)) is not None
        ]
    return []


def _find_model_part(model: Any, key: str, depth: int = 0) -> Any:
    if not isinstance(model, dict):
        return None
    if key in model:
        return model[key]
    if depth < 3:
        for value in model.values():
            found = _find_model_part(value, key, depth + 1)
            if found is not None:
                return found
    return None


def _model_param_names(spec: Any, keys: tuple[str, ...]) -> list[str]:
    if not isinstance(spec, dict):
        return []
    for key in keys:
        if key in spec:
            return [name for name, _ in _model_entries(spec[key])]
    return []


def nbu_model_summary(model: dict[str, Any]) -> dict[str, Any]:
    """Names (never values) of a thing model's properties and services."""
    services = {
        name: {
            "input": _model_param_names(
                spec, ("inputParams", "inputData", "input", "inputs", "params")
            ),
            "output": _model_param_names(
                spec, ("outputParams", "outputData", "output", "outputs")
            ),
        }
        for name, spec in _model_entries(_find_model_part(model, "services"))
    }
    return {
        "fields": sorted(model),
        "properties": sorted(
            name for name, _ in _model_entries(_find_model_part(model, "properties"))
        ),
        "services": services,
        "events": sorted(
            name for name, _ in _model_entries(_find_model_part(model, "events"))
        ),
    }


def nbu_energy_services(summary: dict[str, Any]) -> list[str]:
    """Read-only services of a thing model that look like energy readings."""
    candidates = []
    for name in summary.get("services") or {}:
        lowered = name.lower()
        if not lowered.startswith(_NBU_READ_SERVICE_PREFIXES):
            continue
        if any(word in lowered for word in _NBU_ENERGY_SERVICE_WORDS):
            candidates.append(name)
    candidates.sort(key=lambda name: ("energy" not in name.lower(), name))
    return candidates[:_NBU_MAX_ENERGY_SERVICES]


def _nbu_thing_online(thing: dict[str, Any]) -> bool | None:
    """Online status of an IoT-cloud thing, if its entry has one."""
    status = thing.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        return status == _STATUS_ONLINE
    for key in ("online", "isOnline"):
        value = thing.get(key)
        if isinstance(value, bool):
            return value
    return None


def _merge_device_lists(
    kasa_devices: list[dict[str, Any]], tapo_devices: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge both clouds' lists into one entry per device id.

    For a device listed by both clouds, the entry whose cloud reports it
    online wins; if both or neither do, Tapo-family devices keep the Tapo
    entry and everything else the Kasa entry.
    """
    merged: dict[str, dict[str, Any]] = {}
    for cloud_type, devices in (("kasa", kasa_devices), ("tapo", tapo_devices)):
        for device in devices:
            device_id = device.get("deviceId")
            if not device_id:
                continue
            device["cloud_type"] = cloud_type
            existing = merged.get(device_id)
            if existing is None or _prefer_tapo_entry(device, existing):
                merged[device_id] = device
    return list(merged.values())


def _prefer_tapo_entry(tapo: dict[str, Any], kasa: dict[str, Any]) -> bool:
    tapo_online = tapo.get("status") == _STATUS_ONLINE
    kasa_online = kasa.get("status") == _STATUS_ONLINE
    if tapo_online != kasa_online:
        return tapo_online
    return is_tapo_family(tapo) or is_tapo_family(kasa)
