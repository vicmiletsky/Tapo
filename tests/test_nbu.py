"""Tests for the route through TP-Link's IoT ("NBU") cloud.

Devices on the newer IoT platform (accessPlatform "IOT", e.g. the P410M)
answer -20571 "Device is offline" on both V2 clouds; the Tapo app reaches
them through the IoT cloud's services-sync passthrough.

Every cloud call is mocked; nothing here signs in or talks to a device.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tapo_cloud.api import (
    NBU_SERVICE_ID,
    PATH_APP_SERVICE_URL,
    ROUTE_NBU,
    TPLinkCloud,
    TPLinkCloudBridge,
    TPLinkCloudError,
    TPLinkDeviceOfflineError,
    TPLinkTokenExpiredError,
    TPLinkUnsupportedRequestError,
    is_trusted_nbu_url,
    nbu_url_for_region,
    uses_nbu_cloud,
)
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


def _multiple_response(*responses: dict[str, Any]) -> dict[str, Any]:
    return {
        "outputParams": {
            "responseData": {
                "error_code": 0,
                "result": {"responses": list(responses)},
            }
        }
    }


class FakeSession:
    """aiohttp session stand-in recording POSTs to the IoT cloud."""

    def __init__(self, status: int = 200, answer: Any = None) -> None:
        self.status = status
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        response = MagicMock(status=self.status)
        response.json = AsyncMock(return_value=self.answer)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context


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


# ---- services-sync passthrough ----------------------------------------------


async def test_passthrough_request_matches_the_tapo_app() -> None:
    session = FakeSession(
        answer=_multiple_response(
            {"method": "get_device_info", "error_code": 0, "result": {"device_on": True}}
        )
    )
    tapo = _tapo(session)
    request = {"method": "get_device_info"}

    response = await tapo.async_nbu_passthrough(NBU_URL, "plug/1", request)

    assert response == {
        "method": "get_device_info",
        "error_code": 0,
        "result": {"device_on": True},
    }
    assert smart_result(response) == {"device_on": True}
    (call,) = session.calls
    assert call["url"] == f"{NBU_URL}/v1/things/plug%2F1/services-sync"
    assert call["headers"]["Authorization"] == "ut|tapo-token"
    assert call["headers"]["app-cid"] == "app:TP-Link_Tapo_Android:term-id"
    assert "X-Authorization" not in call["headers"]
    assert json.loads(call["data"]) == {
        "serviceId": "passthrough",
        "inputParams": {
            "requestData": {
                "method": "multipleRequest",
                "params": {"requests": [request]},
            }
        },
    }


async def test_passthrough_reads_string_response_data() -> None:
    answer = {
        "outputParams": {
            "responseData": json.dumps({"error_code": 0, "result": {"device_on": False}})
        }
    }
    tapo = _tapo(FakeSession(answer=answer))
    response = await tapo.async_nbu_passthrough(
        NBU_URL, "plug-1", {"method": "get_device_info"}
    )
    assert smart_result(response) == {"device_on": False}


async def test_device_error_is_left_for_the_smart_layer() -> None:
    tapo = _tapo(
        FakeSession(
            answer=_multiple_response({"method": "get_emeter_data", "error_code": -1})
        )
    )
    response = await tapo.async_nbu_passthrough(
        NBU_URL, "plug-1", {"method": "get_emeter_data"}
    )
    assert response["error_code"] == -1


async def test_offline_device_is_reported_as_offline() -> None:
    tapo = _tapo(FakeSession(answer={"error_code": -20571, "msg": "Device is offline"}))
    with pytest.raises(TPLinkDeviceOfflineError):
        await tapo.async_nbu_passthrough(NBU_URL, "plug-1", {"method": "get_device_info"})


@pytest.mark.parametrize("status", [401, 403])
async def test_refused_token_triggers_a_new_login(status: int) -> None:
    tapo = _tapo(FakeSession(status=status, answer={"message": "Unauthorized"}))
    with pytest.raises(TPLinkTokenExpiredError):
        await tapo.async_nbu_passthrough(NBU_URL, "plug-1", {"method": "get_device_info"})


async def test_other_http_errors_are_cloud_errors() -> None:
    tapo = _tapo(FakeSession(status=500, answer=None))
    with pytest.raises(TPLinkCloudError, match="HTTP 500"):
        await tapo.async_nbu_passthrough(NBU_URL, "plug-1", {"method": "get_device_info"})


async def test_answer_without_output_params_is_an_error() -> None:
    tapo = _tapo(FakeSession(answer={"error_code": 0}))
    with pytest.raises(TPLinkCloudError, match="outputParams"):
        await tapo.async_nbu_passthrough(NBU_URL, "plug-1", {"method": "get_device_info"})


async def test_legacy_iot_requests_are_not_sent() -> None:
    session = FakeSession()
    tapo = _tapo(session)
    with pytest.raises(TPLinkUnsupportedRequestError):
        await tapo.async_nbu_passthrough(
            NBU_URL, "plug-1", {"system": {"get_sysinfo": None}}
        )
    assert session.calls == []


async def test_token_is_never_sent_outside_tplink_domains() -> None:
    session = FakeSession()
    tapo = _tapo(session)
    with pytest.raises(TPLinkCloudError):
        await tapo.async_nbu_passthrough(
            "https://example.org", "plug-1", {"method": "get_device_info"}
        )
    assert session.calls == []


# ---- bridge routing ---------------------------------------------------------


async def test_iot_platform_device_goes_only_through_the_iot_cloud() -> None:
    bridge = _bridge()
    bridge.tapo.async_passthrough = AsyncMock()
    bridge.kasa.async_passthrough = AsyncMock()
    bridge.tapo.async_get_nbu_url = AsyncMock(return_value=NBU_URL)
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        return_value={"method": "get_device_info", "error_code": 0, "result": {}}
    )
    request = {"method": "get_device_info"}

    assert (await bridge.async_device_request(P410M, request))["error_code"] == 0
    bridge.tapo.async_nbu_passthrough.assert_awaited_once_with(
        NBU_URL, "plug-1", request
    )
    bridge.tapo.async_passthrough.assert_not_called()
    bridge.kasa.async_passthrough.assert_not_called()
    assert bridge.diagnostics()["device_routes"] == [ROUTE_NBU]


async def test_other_devices_keep_their_routes() -> None:
    bridge = _bridge()
    bridge.tapo.async_passthrough = AsyncMock(return_value={"error_code": 0})
    bridge.tapo.async_nbu_passthrough = AsyncMock()
    device = {**P410M, "accessPlatform": "BASIC", "status": 1}

    await bridge.async_device_request(device, {"method": "get_device_info"})
    bridge.tapo.async_passthrough.assert_awaited_once()
    bridge.tapo.async_nbu_passthrough.assert_not_called()


async def test_failed_lookup_falls_back_to_the_device_region_once() -> None:
    bridge = _bridge()
    bridge.tapo.async_get_nbu_url = AsyncMock(
        side_effect=TPLinkUnsupportedRequestError("rejected (-20104)")
    )
    bridge.tapo.async_nbu_passthrough = AsyncMock(return_value={"error_code": 0})

    await bridge.async_device_request(P410M, {"method": "get_device_info"})
    await bridge.async_device_request(P410M, {"method": "get_device_info"})

    bridge.tapo.async_get_nbu_url.assert_awaited_once()
    assert bridge.tapo.async_nbu_passthrough.await_args.args[0] == NBU_URL
    assert bridge.diagnostics()["iot_cloud_lookup_error"] == "rejected (-20104)"


async def test_device_without_known_server_is_unsupported() -> None:
    bridge = _bridge()
    bridge.tapo.async_get_nbu_url = AsyncMock(return_value=None)
    bridge.tapo.async_nbu_passthrough = AsyncMock()
    device = {**P410M, "deviceRegion": None}

    with pytest.raises(TPLinkUnsupportedRequestError):
        await bridge.async_device_request(device, {"method": "get_device_info"})
    bridge.tapo.async_nbu_passthrough.assert_not_called()


async def test_expired_token_is_refreshed_once_and_retried() -> None:
    bridge = _bridge()
    bridge.tapo.nbu_url = NBU_URL
    bridge.tapo.refresh_token = "refresh"

    async def refresh() -> None:
        bridge.tapo.token = "new-token"

    bridge.tapo.async_refresh_login = AsyncMock(side_effect=refresh)
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=[TPLinkTokenExpiredError("HTTP 401"), {"error_code": 0}]
    )

    assert await bridge.async_device_request(P410M, {"method": "get_device_info"}) == {
        "error_code": 0
    }
    bridge.tapo.async_refresh_login.assert_awaited_once()
    assert bridge.tapo.async_nbu_passthrough.await_count == 2


async def test_offline_iot_device_is_reported_offline() -> None:
    bridge = _bridge()
    bridge.tapo.nbu_url = NBU_URL
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        side_effect=TPLinkDeviceOfflineError("offline (-20571)")
    )
    with pytest.raises(TPLinkDeviceOfflineError):
        await bridge.async_device_request(P410M, {"method": "get_device_info"})


# ---- end to end through the coordinator --------------------------------------


def _coordinator(bridge: TPLinkCloudBridge):
    from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator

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


async def test_p410m_listed_offline_is_read_and_switched_through_the_iot_cloud() -> None:
    bridge = _bridge()
    bridge.kasa.async_get_device_list = AsyncMock(return_value=[])
    bridge.tapo.async_get_device_list = AsyncMock(return_value=[dict(P410M)])
    bridge.tapo.async_passthrough = AsyncMock(
        side_effect=TPLinkDeviceOfflineError("offline (-20571)")
    )
    bridge.tapo.async_get_nbu_url = AsyncMock(return_value=NBU_URL)
    answers = {
        "get_device_info": {"device_on": True},
        "get_energy_usage": {
            "current_power": 2_100_000,
            "today_energy": 12_400,
            "month_energy": 13_612,
        },
        "get_emeter_data": {"voltage_mv": 230_000, "current_ma": 9_100},
        "set_device_info": {},
    }

    async def device(nbu_url, device_id, request):
        method = request["method"]
        return {"method": method, "error_code": 0, "result": answers[method]}

    bridge.tapo.async_nbu_passthrough = AsyncMock(side_effect=device)
    coordinator = _coordinator(bridge)

    devices = await coordinator._async_update_data()

    plug = devices["plug-1"]
    assert plug.online and plug.reachable
    assert plug.sysinfo["relay_state"] == 1
    assert plug.emeter == {
        "power": 2100.0,
        "voltage": 230.0,
        "current": 9.1,
        "today": 12.4,
        "month": 13.612,
    }
    bridge.tapo.async_passthrough.assert_not_called()

    coordinator.data = devices
    await coordinator.async_send_command(
        "plug-1", {"system": {"set_relay_state": {"state": 0}}}
    )
    assert bridge.tapo.async_nbu_passthrough.await_args.args[2] == {
        "method": "set_device_info",
        "params": {"device_on": False},
    }


async def test_iot_platform_device_is_not_asked_for_legacy_sysinfo() -> None:
    bridge = _bridge()
    bridge.kasa.async_get_device_list = AsyncMock(return_value=[])
    bridge.tapo.async_get_device_list = AsyncMock(return_value=[dict(P410M)])
    bridge.tapo.nbu_url = NBU_URL
    bridge.tapo.async_nbu_passthrough = AsyncMock(
        return_value={"method": "get_device_info", "error_code": -1}
    )
    coordinator = _coordinator(bridge)

    devices = await coordinator._async_update_data()

    assert not devices["plug-1"].reachable
    (call,) = bridge.tapo.async_nbu_passthrough.await_args_list
    assert call.args[2] == {"method": "get_device_info"}
