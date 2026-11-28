"""TP-Link's temporary account lock (-20661) after failed sign-ins.

Every cloud call is mocked; nothing here signs in or talks to a device.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.tapo_cloud import api
from custom_components.tapo_cloud.api import (
    ERR_LOGIN_LOCKED,
    TPLinkAccountLockedError,
    TPLinkCloud,
    TPLinkCloudBridge,
)
from custom_components.tapo_cloud.config_flow import TapoCloudConfigFlow
from custom_components.tapo_cloud.coordinator import TapoCloudCoordinator

LOCKED_NESTED = {
    "error_code": 0,
    "result": {
        "errorCode": "-20661",
        "errorMsg": "Account locked",
        "lockedMinutes": 25,
        "failedAttempts": 10,
    },
}


def _cloud(answer: dict) -> TPLinkCloud:
    cloud = TPLinkCloud(MagicMock(), None, "tapo", "term-id")
    cloud._get_regional_url = AsyncMock(return_value="https://tapo.example")
    cloud._post = AsyncMock(return_value=answer)
    return cloud


# ---- login answers ------------------------------------------------------------


async def test_nested_lock_is_recognised_with_its_minutes() -> None:
    cloud = _cloud(LOCKED_NESTED)
    with pytest.raises(TPLinkAccountLockedError) as err:
        await cloud.async_login("user", "password")
    assert err.value.locked_minutes == 25
    assert err.value.error_code == ERR_LOGIN_LOCKED
    assert "25 minutes" in str(err.value)


async def test_outer_lock_is_recognised() -> None:
    cloud = _cloud(
        {"error_code": -20661, "msg": "Account locked", "result": {"lockedMinutes": 5}}
    )
    with pytest.raises(TPLinkAccountLockedError) as err:
        await cloud.async_login("user", "password")
    assert err.value.locked_minutes == 5


async def test_lock_without_minutes_is_still_a_lock() -> None:
    cloud = _cloud({"error_code": 0, "result": {"errorCode": -20661}})
    with pytest.raises(TPLinkAccountLockedError) as err:
        await cloud.async_login("user", "password")
    assert err.value.locked_minutes is None


async def test_lock_during_code_verification_is_recognised() -> None:
    cloud = _cloud(LOCKED_NESTED)
    with pytest.raises(TPLinkAccountLockedError):
        await cloud.async_verify_mfa("user", "password", "123456")


# ---- bridge -------------------------------------------------------------------


def _bridge() -> TPLinkCloudBridge:
    return TPLinkCloudBridge(MagicMock(), None, "user", "password", "term-id")


async def test_no_password_login_is_sent_while_locked(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(api.time, "monotonic", lambda: now[0])
    bridge = _bridge()
    bridge.kasa.async_login = AsyncMock(
        side_effect=TPLinkAccountLockedError("locked", locked_minutes=10)
    )
    bridge.tapo.async_login = AsyncMock()

    for cloud in (bridge.kasa, bridge.tapo, bridge.kasa):
        with pytest.raises(TPLinkAccountLockedError):
            await bridge._async_ensure_login(cloud)
    bridge.kasa.async_login.assert_awaited_once()
    bridge.tapo.async_login.assert_not_called()

    now[0] += 10 * 60 + 1
    bridge.kasa.async_login = AsyncMock()
    await bridge._async_ensure_login(bridge.kasa)
    bridge.kasa.async_login.assert_awaited_once()


async def test_refresh_token_still_works_while_locked(monkeypatch) -> None:
    monkeypatch.setattr(api.time, "monotonic", lambda: 1000.0)
    bridge = _bridge()
    bridge._locked_until = 2000.0
    bridge.tapo.refresh_token = "refresh"
    bridge.tapo.async_refresh_login = AsyncMock()
    bridge.tapo.async_login = AsyncMock()

    await bridge._async_ensure_login(bridge.tapo)
    bridge.tapo.async_refresh_login.assert_awaited_once()
    bridge.tapo.async_login.assert_not_called()


async def test_lock_without_minutes_holds_off_for_the_default(monkeypatch) -> None:
    monkeypatch.setattr(api.time, "monotonic", lambda: 0.0)
    bridge = _bridge()
    bridge.kasa.async_login = AsyncMock(side_effect=TPLinkAccountLockedError("locked"))
    with pytest.raises(TPLinkAccountLockedError):
        await bridge._async_ensure_login(bridge.kasa)
    assert bridge._locked_until == api.DEFAULT_LOCKED_MINUTES * 60


async def test_locked_account_fails_the_device_list_without_trying_tapo() -> None:
    bridge = _bridge()
    bridge.kasa.async_login = AsyncMock(
        side_effect=TPLinkAccountLockedError("locked", locked_minutes=10)
    )
    bridge.tapo.async_login = AsyncMock()
    with pytest.raises(TPLinkAccountLockedError):
        await bridge.async_get_devices()
    bridge.tapo.async_login.assert_not_called()


async def test_locked_account_is_a_retry_later_not_a_reauth() -> None:
    bridge = MagicMock()
    bridge.async_get_devices = AsyncMock(
        side_effect=TPLinkAccountLockedError("locked for 10 minutes", locked_minutes=10)
    )
    coordinator = MagicMock()
    coordinator.entry.options = {"local_probe": False}
    coordinator.bridge = bridge
    with pytest.raises(UpdateFailed, match="locked for 10 minutes"):
        await TapoCloudCoordinator._async_update_data(coordinator)


# ---- config flow --------------------------------------------------------------


def _flow(kasa_error: Exception | None = None) -> TapoCloudConfigFlow:
    flow = TapoCloudConfigFlow()
    flow._username = "user"
    flow._password = "password"
    flow._cloud_states = {"kasa": "pending", "tapo": "pending"}
    bridge = MagicMock()
    bridge.kasa.async_login = AsyncMock(side_effect=kasa_error)
    bridge.tapo.async_login = AsyncMock()
    bridge.cloud_for = lambda cloud_type: getattr(bridge, cloud_type)
    flow._bridge = bridge
    return flow


async def test_flow_reports_the_lock_and_skips_the_other_cloud() -> None:
    flow = _flow(TPLinkAccountLockedError("locked", locked_minutes=25))

    assert await flow._async_advance() is None
    flow._bridge.tapo.async_login.assert_not_called()
    assert flow._login_error() == "account_locked"
    assert flow._error_placeholders() == {"minutes": "25"}


async def test_flow_reports_a_lock_without_minutes() -> None:
    flow = _flow(TPLinkAccountLockedError("locked"))
    assert await flow._async_advance() is None
    assert flow._login_error() == "account_locked_later"


async def test_flow_does_not_sign_in_again_while_locked(monkeypatch) -> None:
    from custom_components.tapo_cloud import config_flow

    now = [1000.0]
    monkeypatch.setattr(config_flow.time, "monotonic", lambda: now[0])
    flow = _flow(TPLinkAccountLockedError("locked", locked_minutes=25))
    await flow._async_advance()
    flow._async_create_bridge = AsyncMock()

    now[0] += 5 * 60
    result = await flow.async_step_user({"username": "User ", "password": "new"})

    flow._async_create_bridge.assert_not_called()
    assert result["errors"] == {"base": "account_locked"}
    assert result["description_placeholders"] == {"minutes": "20"}


async def test_flow_code_step_reports_the_lock() -> None:
    flow = _flow()
    flow._mfa_cloud = "tapo"
    flow._bridge.tapo.async_verify_mfa = AsyncMock(
        side_effect=TPLinkAccountLockedError("locked", locked_minutes=15)
    )
    result = await flow.async_step_mfa({"code": "123456"})
    assert result["errors"] == {"base": "account_locked"}
    assert result["description_placeholders"]["minutes"] == "15"
