"""Tests for the route through TP-Link's IoT ("NBU") cloud.

Devices on the newer IoT platform (accessPlatform "IOT", e.g. the P410M)
answer -20571 "Device is offline" on both V2 clouds; the Tapo app reaches
them through the IoT cloud's thing API: the device shadow for state and
switching, and the usage endpoint for energy.

Every cloud call is mocked; nothing here signs in or talks to a device.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import (
    NBU_ONLINE_KEY,
    NBU_SERVICE_ID,
    PATH_APP_SERVICE_URL,
    ROUTE_NBU,
    SMART_ERR_UNKNOWN_METHOD,
    TPLinkCloud,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkCommandNotAllowedError,
    TPLinkDeviceOfflineError,
    TPLinkTokenExpiredError,
    TPLinkUnsupportedRequestError,
    is_trusted_nbu_url,
    nbu_url_for_region,
    uses_nbu_cloud,
)
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator
from custom_components.tapo_cloud.smart import smart_result

TAPO_HOST = "https://tapo-v2.example"
NBU_URL = "https://euw1-app-server.iot.i.tplinknbu.com"
P410M = {
    "deviceId": "plug-1",
    "deviceType": "SMART.TAPOPLUG",
    "deviceModel": "P410M(EU)",
    "accessPlatform": "IOT",
    "deviceRegion": "eu-west-1",
    "status": 0,
    "cloud_type": "tapo",
    "appServerUrlV2": TAPO_HOST,
}
SHADOW = {
    "thingName": "plug-1",
    "version": 12,
    "state": {"desired": {"on": False}, "reported": {"on": True, "power_mw": 2300}},
}
SCHEMA_REJECTED = {"code": 400, "message": "[abc.123] MODEL_SCHEMA_CHECK_FAILED"}


class FakeSession:
    """aiohttp session stand-in answering IoT-cloud requests from a handler."""

    def __init__(self, handler=None) -> None:
        self.handler = handler or (lambda method, url, kwargs: (200, {}))
        self.calls: list[dict[str, Any]] = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        status, answer = self.handler(method, url, kwargs)
        response = MagicMock(status=status)
        response.json = AsyncMock(return_value=answer)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context


def _answers(status: int = 200, answer: Any = None) -> FakeSession:
    return FakeSession(lambda *_: (status, answer))


def _tapo(session: Any = None) -> TPLinkCloud:
    cloud = TPLinkCloud(session or MagicMock(), None, "tapo", "term-id")
    cloud.host = TAPO_HOST
    cloud.token = "tapo-token"
    return cloud


def _bridge() -> TPLinkCloudBridge:
    bridge = TPLinkCloudBridge(MagicMock(), None, "user", "password", "term-id")
    bridge.kasa.token = "kasa-token"
    bridge.tapo.token = "tapo-token"
    bridge.tapo.host = TAPO_HOST
    bridge.tapo.nbu_url = NBU_URL
    return bridge


# ---- helpers ----------------------------------------------------------------


def test_only_iot_platform_devices_use_the_iot_cloud() -> None:
    assert uses_nbu_cloud(P410M)
    assert uses_nbu_cloud({**P410M, "accessPlatform": "iot"})
    assert not uses_nbu_cloud({**P410M, "accessPlatform": "BASIC"})
    assert not uses_nbu_cloud({"deviceType": "SMART.TAPOPLUG"})


@pytest.mark.parametrize(
    ("region", "code"),
    [("eu-west-1", "euw1"), ("us-east-1", "use1"), ("ap-southeast-1", "aps1")],
)
def test_region_fallback_follows_the_known_hosts(region: str, code: str) -> None:
    assert nbu_url_for_region(region) == f"https://{code}-app-server.iot.i.tplinknbu.com"


@pytest.mark.parametrize("region", [None, "", "eu", "eu-west", "eu-west-x", "e.u-west-1"])
def test_region_fallback_ignores_unknown_shapes(region: Any) -> None:
    assert nbu_url_for_region(region) is None


@pytest.mark.parametrize(
    ("url", "trusted"),
    [
        (NBU_URL, True),
        ("https://use1-app-server.iot.i.tplinkcloud.com", True),
        ("http://euw1-app-server.iot.i.tplinknbu.com", False),
        ("https://tplinknbu.com.example.org", False),
        ("https://eviltplinknbu.com", False),
        (None, False),
    ],
)
def test_token_only_goes_to_tplink_hosts(url: Any, trusted: bool) -> None:
    assert is_trusted_nbu_url(url) is trusted


# ---- server lookup ----------------------------------------------------------


async def test_server_is_looked_up_like_the_tapo_app_and_cached() -> None:
    tapo = _tapo()
    tapo._post = AsyncMock(
        return_value={
            "error_code": 0,
            "result": {"serviceUrls": {NBU_SERVICE_ID: NBU_URL + "/"}},
        }
    )
    assert await tapo.async_get_nbu_url() == NBU_URL
    assert await tapo.async_get_nbu_url() == NBU_URL
    tapo._post.assert_awaited_once_with(
        TAPO_HOST, PATH_APP_SERVICE_URL, {"serviceIds": [NBU_SERVICE_ID]}
    )


async def test_server_outside_tplink_domains_is_ignored() -> None:
    tapo = _tapo()
    tapo._post = AsyncMock(
        return_value={
            "error_code": 0,
            "result": {"serviceUrls": {NBU_SERVICE_ID: "https://example.org"}},
        }
    )
    assert await tapo.async_get_nbu_url() is None
    assert tapo.nbu_url is None


# ---- requests -----------------------------------------------------------------


async def test_requests_carry_the_tapo_app_headers() -> None:
    session = _answers(200, {"shadows": [SHADOW]})
    await _tapo(session).async_nbu_shadow(NBU_URL, "plug-1")
    (call,) = session.calls
    assert call["headers"]["Authorization"] == "ut|tapo-token"
    assert call["headers"]["app-cid"] == "app:TP-Link_Tapo_Android:term-id"
    assert "X-Authorization" not in call["headers"]


@pytest.mark.parametrize("status", [401, 403])
async def test_refused_token_triggers_a_new_login(status: int) -> None:
    tapo = _tapo(_answers(status, {"message": "Unauthorized"}))
    with pytest.raises(TPLinkTokenExpiredError):
        await tapo.async_nbu_shadow(NBU_URL, "plug-1")


async def test_schema_rejection_is_recognised() -> None:
    tapo = _tapo(_answers(400, SCHEMA_REJECTED))
    with pytest.raises(TPLinkCommandNotAllowedError):
        await tapo.async_nbu_passthrough(NBU_URL, "plug-1", {"method": "get_device_info"})


@pytest.mark.parametrize("status", [408, 504])
async def test_device_timeout_is_offline(status: int) -> None:
    tapo = _tapo(_answers(status, None))
    with pytest.raises(TPLinkDeviceOfflineError):
        await tapo.async_nbu_usage(NBU_URL, "plug-1")


async def test_offline_error_code_is_offline() -> None:
    tapo = _tapo(_answers(200, {"error_code": -20571, "msg": "Device is offline"}))
    with pytest.raises(TPLinkDeviceOfflineError):
        await tapo.async_nbu_shadow(NBU_URL, "plug-1")


async def test_other_http_errors_are_cloud_errors() -> None:
    tapo = _tapo(_answers(500, None))
    with pytest.raises(TPLinkCloudError, match="HTTP 500"):
        await tapo.async_nbu_shadow(NBU_URL, "plug-1")


async def test_token_is_never_sent_outside_tplink_domains() -> None:
    session = FakeSession()
    with pytest.raises(TPLinkCloudError):
        await _tapo(session).async_nbu_shadow("https://example.org", "plug-1")
    assert session.calls == []


# ---- thing API --------------------------------------------------------------


async def test_things_are_listed() -> None:
    session = _answers(200, {"data": [{"thingName": "plug-1", "status": 1}]})
    things = await _tapo(session).async_nbu_things(NBU_URL)
    assert things == [{"thingName": "plug-1", "status": 1}]
    (call,) = session.calls
    assert (call["method"], call["url"]) == ("GET", f"{NBU_URL}/v1/things")
    assert call["params"] == {"page": "0"}


async def test_thing_list_may_be_a_bare_list() -> None:
    session = _answers(200, [{"thingName": "plug-1"}])
    assert await _tapo(session).async_nbu_things(NBU_URL) == [{"thingName": "plug-1"}]


async def test_shadow_is_read() -> None:
    session = _answers(200, {"shadows": [SHADOW], "failThingList": []})
    assert await _tapo(session).async_nbu_shadow(NBU_URL, "plug-1") == SHADOW
    (call,) = session.calls
    assert (call["method"], call["url"]) == ("GET", f"{NBU_URL}/v1/things/shadows")
    assert call["params"] == {"thingNames": "plug-1"}


async def test_missing_shadow_is_an_error() -> None:
    tapo = _tapo(_answers(200, {"shadows": [], "failThingList": ["plug-1"]}))
    with pytest.raises(TPLinkCloudError, match="no shadow"):
        await tapo.async_nbu_shadow(NBU_URL, "plug-1")


async def test_switching_writes_the_desired_state_with_the_next_version() -> None:
    def handler(method, url, kwargs):
        if method == "GET":
            return 200, {"shadows": [{**SHADOW, "thingName": "plug/1"}]}
        return 200, {}

    session = FakeSession(handler)
    await _tapo(session).async_nbu_set_shadow(NBU_URL, "plug/1", {"on": False})
    write = session.calls[-1]
    assert (write["method"], write["url"]) == (
        "PATCH",
        f"{NBU_URL}/v1/things/plug%2F1/shadows",
    )
    assert json.loads(write["data"]) == {"state": {"desired": {"on": False}}, "version": 13}


async def test_stale_version_is_retried_with_the_current_one() -> None:
    writes: list[int] = []

    def handler(method, url, kwargs):
        if method == "GET":
            return 200, {"shadows": [SHADOW]}
        version = json.loads(kwargs["data"])["version"]
        writes.append(version)
        if version == 13:
            return 200, {"code": 11000, "data": {"curVersion": 20}}
        return 200, {"code": 0}

    await _tapo(FakeSession(handler)).async_nbu_set_shadow(NBU_URL, "plug-1", {"on": True})
    assert writes == [13, 21]


async def test_refused_write_is_an_error() -> None:
    def handler(method, url, kwargs):
        if method == "GET":
            return 200, {"shadows": [SHADOW]}
        return 200, {"code": 1, "message": "nope"}

    with pytest.raises(TPLinkCloudError, match="nope"):
        await _tapo(FakeSession(handler)).async_nbu_set_shadow(
            NBU_URL, "plug-1", {"on": True}
        )


async def test_usage_is_read_from_energy_usage() -> None:
    usage = {"current_power": 2_100_000, "today_energy": 12_400}
    session = _answers(200, {"energy_usage": usage})
    assert await _tapo(session).async_nbu_usage(NBU_URL, "plug-1") == usage
    assert session.calls[0]["url"] == f"{NBU_URL}/v1/things/plug-1/usage"


async def test_flat_usage_is_returned_as_is() -> None:
    usage = {"current_power": 1250, "today_energy": 10}
    assert await _tapo(_answers(200, usage)).async_nbu_usage(NBU_URL, "plug-1") == usage


# ---- services-sync passthrough ----------------------------------------------


async def test_passthrough_request_matches_the_tapo_app() -> None:
    session = _answers(
        200,
        {
            "outputParams": {
                "responseData": {
                    "error_code": 0,
                    "result": {
                        "responses": [
                            {"method": "get_led_info", "error_code": 0, "result": {"x": 1}}
                        ]
                    },
                }
            }
        },
    )
    request = {"method": "get_led_info"}
    response = await _tapo(session).async_nbu_passthrough(NBU_URL, "plug-1", request)

    assert smart_result(response) == {"x": 1}
    (call,) = session.calls
    assert (call["method"], call["url"]) == (
        "POST",
        f"{NBU_URL}/v1/things/plug-1/services-sync",
    )
    assert json.loads(call["data"]) == {
        "serviceId": "passthrough",
        "inputParams": {
            "requestData": {"method": "multipleRequest", "params": {"requests": [request]}}
        },
    }


async def test_passthrough_reads_string_response_data() -> None:
    answer = {
        "outputParams": {
            "responseData": json.dumps({"error_code": 0, "result": {"device_on": False}})
        }
    }
    response = await _tapo(_answers(200, answer)).async_nbu_passthrough(
        NBU_URL, "plug-1", {"method": "get_device_info"}
    )
    assert smart_result(response) == {"device_on": False}


async def test_passthrough_without_output_params_is_an_error() -> None:
    tapo = _tapo(_answers(200, {"error_code": 0}))
    with pytest.raises(TPLinkCloudError, match="outputParams"):
        await tapo.async_nbu_passthrough(NBU_URL, "plug-1", {"method": "get_led_info"})


async def test_legacy_iot_requests_are_not_sent() -> None:
    session = FakeSession()
    with pytest.raises(TPLinkUnsupportedRequestError):
        await _tapo(session).async_nbu_passthrough(
            NBU_URL, "plug-1", {"system": {"get_sysinfo": None}}
        )
    assert session.calls == []


# ---- bridge -------------------------------------------------------------------


async def test_state_comes_from_the_reported_shadow() -> None:
    bridge = _bridge()
    bridge.tapo.async_passthrough = AsyncMock()
    bridge.kasa.async_passthrough = AsyncMock()
    bridge.tapo.async_nbu_shadow = AsyncMock(return_value=SHADOW)

    response = await bridge.async_device_request(P410M, {"method": "get_device_info"})

    assert smart_result(response) == {"on": True, "power_mw": 2300, "device_on": True}
    bridge.tapo.async_nbu_shadow.assert_awaited_once_with(NBU_URL, "plug-1")
    bridge.tapo.async_passthrough.assert_not_called()
    bridge.kasa.async_passthrough.assert_not_called()
    diagnostics = bridge.diagnostics()
    assert diagnostics["device_routes"] == [ROUTE_NBU]
    assert diagnostics["iot_cloud_fields"]["shadow_reported"] == ["on", "power_mw"]


async def test_device_listed_offline_by_the_iot_cloud_is_not_read() -> None:
    bridge = _bridge()
    bridge.tapo.async_nbu_shadow = AsyncMock(return_value=SHADOW)
    with pytest.raises(TPLinkDeviceOfflineError):
        await bridge.async_device_request(
            {**P410M, NBU_ONLINE_KEY: False}, {"method": "get_device_info"}
        )
    bridge.tapo.async_nbu_shadow.assert_not_called()


async def test_energy_comes_from_usage() -> None:
    bridge = _bridge()
    usage = {"current_power": 2_100_000, "today_energy": 12_400}
    bridge.tapo.async_nbu_usage = AsyncMock(return_value=usage)
    response = await bridge.async_device_request(P410M, {"method": "get_energy_usage"})
    assert smart_result(response) == usage


async def test_switching_goes_through_the_shadow() -> None:
    bridge = _bridge()
    bridge.tapo.async_nbu_set_shadow = AsyncMock()
    request = {"method": "set_device_info", "params": {"device_on": False}}
    assert await bridge.async_device_request(P410M, request) == {
        "error_code": 0,
        "result": {},
    }
    bridge.tapo.async_nbu_set_shadow.assert_awaited_once_with(
        NBU_URL, "plug-1", {"on": False}
    )


async def test_other_methods_refused_by_the_model_become_device_errors() -> None:
    bridge = _bridge()
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=TPLinkCommandNotAllowedError("schema")
    )
    response = await bridge.async_device_request(P410M, {"method": "get_emeter_data"})
    assert response["error_code"] == SMART_ERR_UNKNOWN_METHOD


async def test_other_devices_keep_their_routes() -> None:
    bridge = _bridge()
    bridge.tapo.async_passthrough = AsyncMock(return_value={"error_code": 0})
    bridge.tapo.async_nbu_shadow = AsyncMock()
    device = {**P410M, "accessPlatform": "BASIC", "status": 1}

    await bridge.async_device_request(device, {"method": "get_device_info"})
    bridge.tapo.async_passthrough.assert_awaited_once()
    bridge.tapo.async_nbu_shadow.assert_not_called()


async def test_failed_lookup_falls_back_to_the_device_region_once() -> None:
    bridge = _bridge()
    bridge.tapo.nbu_url = None
    bridge.tapo.async_get_nbu_url = AsyncMock(
        side_effect=TPLinkUnsupportedRequestError("rejected (-20104)")
    )
    bridge.tapo.async_nbu_shadow = AsyncMock(return_value=SHADOW)

    await bridge.async_device_request(P410M, {"method": "get_device_info"})
    await bridge.async_device_request(P410M, {"method": "get_device_info"})

    bridge.tapo.async_get_nbu_url.assert_awaited_once()
    assert bridge.tapo.async_nbu_shadow.await_args.args[0] == NBU_URL
    assert bridge.diagnostics()["iot_cloud_lookup_error"] == "rejected (-20104)"


async def test_device_without_known_server_is_unsupported() -> None:
    bridge = _bridge()
    bridge.tapo.nbu_url = None
    bridge.tapo.async_get_nbu_url = AsyncMock(return_value=None)
    bridge.tapo.async_nbu_shadow = AsyncMock()
    device = {**P410M, "deviceRegion": None}

    with pytest.raises(TPLinkUnsupportedRequestError):
        await bridge.async_device_request(device, {"method": "get_device_info"})
    bridge.tapo.async_nbu_shadow.assert_not_called()


async def test_expired_token_is_refreshed_once_and_retried() -> None:
    bridge = _bridge()
    bridge.tapo.refresh_token = "refresh"

    async def refresh() -> None:
        bridge.tapo.token = "new-token"

    bridge.tapo.async_refresh_login = AsyncMock(side_effect=refresh)
    bridge.tapo.async_nbu_shadow = AsyncMock(
        side_effect=[TPLinkTokenExpiredError("HTTP 401"), SHADOW]
    )

    response = await bridge.async_device_request(P410M, {"method": "get_device_info"})
    assert smart_result(response)["device_on"] is True
    bridge.tapo.async_refresh_login.assert_awaited_once()


# ---- online status from the IoT cloud ------------------------------------------


def _listing_bridge(things: Any) -> TPLinkCloudBridge:
    bridge = _bridge()
    bridge.kasa.async_get_device_list = AsyncMock(return_value=[])
    bridge.tapo.async_get_device_list = AsyncMock(return_value=[dict(P410M)])
    if isinstance(things, Exception):
        bridge.tapo.async_nbu_things = AsyncMock(side_effect=things)
    else:
        bridge.tapo.async_nbu_things = AsyncMock(return_value=things)
    return bridge


@pytest.mark.parametrize(
    ("thing", "online", "status"),
    [
        ({"thingName": "plug-1", "status": 1}, True, 1),
        ({"thingName": "plug-1", "status": 0}, False, 0),
        ({"thingName": "plug-1", "isOnline": True}, True, 1),
    ],
)
async def test_iot_cloud_status_replaces_the_v2_status(
    thing: dict, online: bool, status: int
) -> None:
    bridge = _listing_bridge([thing, {"thingName": "other", "status": 1}])
    (device,) = await bridge.async_get_devices()
    assert device[NBU_ONLINE_KEY] is online
    assert device["status"] == status
    assert bridge.diagnostics()["iot_cloud_fields"]["thing"] == sorted(thing)


async def test_thing_without_status_keeps_the_v2_status() -> None:
    bridge = _listing_bridge([{"thingName": "plug-1"}])
    (device,) = await bridge.async_get_devices()
    assert NBU_ONLINE_KEY not in device
    assert device["status"] == 0


async def test_failed_thing_list_keeps_the_device_list_working() -> None:
    bridge = _listing_bridge(TPLinkCloudError("HTTP 500"))
    (device,) = await bridge.async_get_devices()
    assert NBU_ONLINE_KEY not in device
    assert bridge.diagnostics()["iot_cloud_status_error"] == "HTTP 500"


async def test_thing_list_is_not_fetched_without_iot_devices() -> None:
    bridge = _listing_bridge([])
    bridge.tapo.async_get_device_list = AsyncMock(
        return_value=[{**P410M, "accessPlatform": "BASIC"}]
    )
    await bridge.async_get_devices()
    bridge.tapo.async_nbu_things.assert_not_called()


# ---- end to end through the coordinator --------------------------------------


def _coordinator(bridge: TPLinkCloudBridge) -> TapoCloudCoordinator:
    coordinator = TapoCloudCoordinator.__new__(TapoCloudCoordinator)
    coordinator.entry = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.entry.data = {}
    coordinator.bridge = bridge
    coordinator.hass = MagicMock()
    coordinator.data = None
    coordinator._emeter_support = {}
    coordinator._protocols = {}
    coordinator._probe_after = {}
    coordinator._emeter_data_support = {}
    return coordinator


async def test_p410m_is_read_and_switched_through_the_iot_cloud() -> None:
    bridge = _listing_bridge([{"thingName": "plug-1", "status": 1}])
    bridge.tapo.async_passthrough = AsyncMock(
        side_effect=TPLinkDeviceOfflineError("offline (-20571)")
    )
    bridge.tapo.async_nbu_shadow = AsyncMock(return_value=SHADOW)
    bridge.tapo.async_nbu_usage = AsyncMock(
        return_value={
            "current_power": 2_100_000,
            "today_energy": 12_400,
            "month_energy": 13_612,
        }
    )
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=TPLinkCommandNotAllowedError("schema")
    )
    bridge.tapo.async_nbu_set_shadow = AsyncMock()
    coordinator = _coordinator(bridge)

    devices = await coordinator._async_update_data()

    plug = devices["plug-1"]
    assert plug.online and plug.reachable
    assert plug.sysinfo["relay_state"] == 1
    assert plug.emeter == {"power": 2100.0, "today": 12.4, "month": 13.612}
    bridge.tapo.async_passthrough.assert_not_called()

    # get_emeter_data is not allowed for the model: asked once, then not again.
    await coordinator._async_update_data()
    assert bridge.tapo.async_nbu_passthrough.await_count == 1

    coordinator.data = devices
    await coordinator.async_send_command(
        "plug-1", {"system": {"set_relay_state": {"state": 0}}}
    )
    bridge.tapo.async_nbu_set_shadow.assert_awaited_once_with(
        NBU_URL, "plug-1", {"on": False}
    )


async def test_p410m_offline_in_the_iot_cloud_is_not_shown_with_stale_state() -> None:
    bridge = _listing_bridge([{"thingName": "plug-1", "status": 0}])
    bridge.tapo.async_nbu_shadow = AsyncMock(return_value=SHADOW)
    coordinator = _coordinator(bridge)

    devices = await coordinator._async_update_data()

    assert not devices["plug-1"].online
    assert devices["plug-1"].sysinfo is None
    bridge.tapo.async_nbu_shadow.assert_not_called()


# ---- energy sources -----------------------------------------------------------


async def test_unwrapped_passthrough_sends_the_request_as_is() -> None:
    session = _answers(
        200, {"outputParams": {"responseData": {"error_code": 0, "result": {"a": 1}}}}
    )
    request = {"method": "get_energy_usage"}
    response = await _tapo(session).async_nbu_passthrough(
        NBU_URL, "plug-1", request, wrapped=False
    )
    assert smart_result(response) == {"a": 1}
    assert json.loads(session.calls[0]["data"])["inputParams"] == {"requestData": request}


async def test_energy_falls_back_to_the_passthrough_and_remembers_it() -> None:
    bridge = _bridge()
    usage = {"current_power": 2_100_000, "today_energy": 12_400}
    bridge.tapo.async_nbu_usage = AsyncMock(
        side_effect=TPLinkDeviceOfflineError("did not answer (HTTP 408)")
    )
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        return_value={"method": "get_energy_usage", "error_code": 0, "result": usage}
    )
    request = {"method": "get_energy_usage"}

    assert smart_result(await bridge.async_device_request(P410M, request)) == usage
    assert bridge.tapo.async_nbu_passthrough.await_args.kwargs == {"wrapped": False}

    bridge.tapo.async_nbu_usage.reset_mock()
    await bridge.async_device_request(P410M, request)
    bridge.tapo.async_nbu_usage.assert_not_called()
    assert bridge.diagnostics()["iot_cloud_energy_sources"] == ["passthrough"]


async def test_refused_energy_sources_are_not_asked_again() -> None:
    bridge = _bridge()
    bridge.tapo.async_nbu_usage = AsyncMock(
        side_effect=TPLinkUnsupportedRequestError("HTTP 404")
    )
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=TPLinkCommandNotAllowedError("schema")
    )
    request = {"method": "get_energy_usage"}

    response = await bridge.async_device_request(P410M, request)
    assert response["error_code"] == SMART_ERR_UNKNOWN_METHOD
    assert bridge.tapo.async_nbu_passthrough.await_count == 2

    await bridge.async_device_request(P410M, request)
    bridge.tapo.async_nbu_usage.assert_awaited_once()
    assert bridge.tapo.async_nbu_passthrough.await_count == 2


async def test_energy_timeout_is_a_retry_later_with_the_reason(monkeypatch) -> None:
    from custom_components.tapo_cloud import api

    now = [1000.0]
    monkeypatch.setattr(api.time, "monotonic", lambda: now[0])
    bridge = _bridge()
    bridge.tapo.async_nbu_usage = AsyncMock(
        side_effect=TPLinkDeviceOfflineError("did not answer (HTTP 408)")
    )
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=TPLinkCommandNotAllowedError("schema")
    )
    with pytest.raises(TPLinkCloudError, match="HTTP 408"):
        await bridge.async_device_request(P410M, {"method": "get_energy_usage"})
    assert "usage: did not answer (HTTP 408)" in bridge.diagnostics()["iot_cloud_errors"][
        "energy"
    ]

    # Not asked again for 10 minutes: no 10-second wait on every poll.
    bridge.tapo.async_nbu_usage.side_effect = None
    bridge.tapo.async_nbu_usage.return_value = {"today_energy": 1}
    now[0] += 5 * 60
    with pytest.raises(TPLinkCloudError, match="asking again in 5 minutes"):
        await bridge.async_device_request(P410M, {"method": "get_energy_usage"})
    bridge.tapo.async_nbu_usage.assert_awaited_once()

    # Then the usage endpoint is asked again; the refused ones are not.
    now[0] += 5 * 60 + 1
    response = await bridge.async_device_request(P410M, {"method": "get_energy_usage"})
    assert smart_result(response) == {"today_energy": 1}
    assert "energy" not in bridge.diagnostics()["iot_cloud_errors"]
    assert bridge.tapo.async_nbu_passthrough.await_count == 2


# ---- thing model and its services ------------------------------------------------

from custom_components.tapo_cloud.api import (
    NBU_MODEL_KEY,
    nbu_energy_services,
    nbu_model_summary,
)
from custom_components.tapo_cloud.smart import smart_energy_to_emeter

MODEL = {
    "thingModelId": "m-1",
    "properties": [{"identifier": "on"}, {"identifier": "overcurrent_status"}],
    "services": [
        {"identifier": "clearEnergyData", "inputData": []},
        {"identifier": "getEnergyUsage", "outputData": [{"identifier": "current_power"}]},
        {"identifier": "getAutoOffRemainTime"},
        {"identifier": "setPowerProtection"},
        {"identifier": "reverseStatus"},
    ],
    "events": [],
}


def test_model_summary_lists_names_only() -> None:
    summary = nbu_model_summary(MODEL)
    assert summary["properties"] == ["on", "overcurrent_status"]
    assert summary["services"]["getEnergyUsage"] == {"input": [], "output": ["current_power"]}
    assert summary["fields"] == ["events", "properties", "services", "thingModelId"]


def test_model_summary_reads_nested_and_mapping_shapes() -> None:
    model = {"data": {"model": {"services": {"getPowerData": {"inputParams": {"a": 1}}}}}}
    summary = nbu_model_summary(model)
    assert summary["services"] == {"getPowerData": {"input": ["a"], "output": []}}
    assert summary["properties"] == []


def test_only_read_style_energy_services_are_chosen() -> None:
    services = nbu_energy_services(nbu_model_summary(MODEL))
    assert services == ["getEnergyUsage"]
    many = {"services": {f"get{n}Power": {} for n in "ABCDEF"} | {"queryEnergyData": {}}}
    chosen = nbu_energy_services(many)
    assert chosen[0] == "queryEnergyData" and len(chosen) == 4
    assert not [s for s in chosen if s.lower().startswith(("clear", "set", "reset"))]


def test_usage_answer_may_carry_emeter_fields() -> None:
    readings = smart_energy_to_emeter({"current_power": 2000, "energy_wh": 59_321})
    assert readings == {"power": 2.0, "total": 59.321}


async def test_thing_list_records_the_model_id() -> None:
    bridge = _listing_bridge([{"thingName": "plug-1", "status": 1, "thingModelId": 42}])
    (device,) = await bridge.async_get_devices()
    assert device[NBU_MODEL_KEY] == "42"


def _model_bridge() -> TPLinkCloudBridge:
    bridge = _bridge()
    bridge.tapo.async_nbu_thing_model = AsyncMock(return_value=MODEL)
    bridge.tapo.async_nbu_usage = AsyncMock(
        side_effect=TPLinkDeviceOfflineError("did not answer (HTTP 408)")
    )
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=TPLinkCommandNotAllowedError("schema")
    )
    return bridge


async def test_energy_comes_from_the_models_energy_service() -> None:
    bridge = _model_bridge()
    bridge.tapo.async_nbu_service = AsyncMock(
        return_value={"energy_usage": {"current_power": 2_100_000, "today_energy": 12_400}}
    )
    device = {**P410M, NBU_MODEL_KEY: "m-1"}

    response = await bridge.async_device_request(device, {"method": "get_energy_usage"})

    assert smart_result(response) == {"current_power": 2_100_000, "today_energy": 12_400}
    called = [call.args[2] for call in bridge.tapo.async_nbu_service.await_args_list]
    assert called == ["getEnergyUsage"]
    bridge.tapo.async_nbu_thing_model.assert_awaited_once_with(NBU_URL, "m-1")
    diagnostics = bridge.diagnostics()
    assert diagnostics["iot_cloud_energy_sources"] == ["service:getEnergyUsage"]
    assert "getEnergyUsage" in diagnostics["iot_cloud_models"]["m-1"]["services"]
    assert diagnostics["iot_cloud_fields"]["service:getEnergyUsage"] == [
        "energy_usage",
        "energy_usage.current_power",
        "energy_usage.today_energy",
    ]

    # Remembered: the service comes first next time, the model is not re-read.
    bridge.tapo.async_nbu_usage.reset_mock()
    await bridge.async_device_request(device, {"method": "get_energy_usage"})
    bridge.tapo.async_nbu_usage.assert_not_called()
    bridge.tapo.async_nbu_thing_model.assert_awaited_once()


async def test_service_without_readings_is_not_asked_again() -> None:
    bridge = _model_bridge()
    bridge.tapo.async_nbu_service = AsyncMock(return_value={"remain_time": 0})
    device = {**P410M, NBU_MODEL_KEY: "m-1"}

    # The usage endpoint only timed out, so this stays a retry-later.
    for _ in range(2):
        with pytest.raises(TPLinkCloudError, match="without energy readings|timed out"):
            await bridge.async_device_request(device, {"method": "get_energy_usage"})
    bridge.tapo.async_nbu_service.assert_awaited_once()
    assert bridge.diagnostics()["iot_cloud_fields"]["service:getEnergyUsage"] == [
        "remain_time"
    ]


async def test_unreadable_model_is_recorded_and_not_asked_again() -> None:
    bridge = _model_bridge()
    bridge.tapo.async_nbu_thing_model = AsyncMock(side_effect=TPLinkCloudError("HTTP 500"))
    bridge.tapo.async_nbu_service = AsyncMock()
    device = {**P410M, NBU_MODEL_KEY: "m-1"}

    for _ in range(2):
        with pytest.raises(TPLinkCloudError):
            await bridge.async_device_request(device, {"method": "get_energy_usage"})
    bridge.tapo.async_nbu_thing_model.assert_awaited_once()
    bridge.tapo.async_nbu_service.assert_not_called()
    assert bridge.diagnostics()["iot_cloud_errors"]["model"] == "HTTP 500"


async def test_model_and_service_requests() -> None:
    session = _answers(200, {"outputParams": {"current_power": 5}})
    tapo = _tapo(session)
    assert await tapo.async_nbu_service(NBU_URL, "plug-1", "getEnergyUsage") == {
        "current_power": 5
    }
    call = session.calls[0]
    assert (call["method"], call["url"]) == (
        "POST",
        f"{NBU_URL}/v1/things/plug-1/services-sync",
    )
    assert json.loads(call["data"]) == {"serviceId": "getEnergyUsage", "inputParams": {}}

    session = _answers(200, MODEL)
    assert await _tapo(session).async_nbu_thing_model(NBU_URL, "m-1") == MODEL
    assert session.calls[0]["url"] == f"{NBU_URL}/v1/things/models/m-1"
