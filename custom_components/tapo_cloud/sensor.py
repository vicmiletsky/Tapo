"""Sensor platform: energy monitoring and signal readings via the cloud."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CloudDevice, TapoCloudCoordinator
from .entity import TapoCloudEntity


@dataclass(frozen=True, kw_only=True)
class TapoCloudSensorDescription(SensorEntityDescription):
    """Describes one reading: from the emeter, or from the device info."""

    emeter_key: str | None = None
    info_key: str | None = None


def _reading(device: CloudDevice, description: TapoCloudSensorDescription):
    """The description's value for a device, or None."""
    if description.emeter_key is not None:
        if not device.emeter_supported or not device.emeter:
            return None
        return device.emeter.get(description.emeter_key)
    if description.info_key is not None and device.sysinfo:
        smart_info = device.sysinfo.get("smart_info") or {}
        value = smart_info.get(description.info_key)
        if value is None:
            value = device.sysinfo.get(description.info_key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


SENSOR_DESCRIPTIONS: tuple[TapoCloudSensorDescription, ...] = (
    TapoCloudSensorDescription(
        key="current_power",
        emeter_key="power",
        translation_key="current_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=1,
    ),
    TapoCloudSensorDescription(
        key="voltage",
        emeter_key="voltage",
        translation_key="voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
    ),
    TapoCloudSensorDescription(
        key="current",
        emeter_key="current",
        translation_key="current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    ),
    TapoCloudSensorDescription(
        key="total_energy",
        emeter_key="total",
        translation_key="total_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    # Tapo plugs: counters that reset at midnight / on the 1st. Total
    # increasing handles the resets, so these work in the Energy dashboard.
    TapoCloudSensorDescription(
        key="today_energy",
        emeter_key="today",
        translation_key="today_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    TapoCloudSensorDescription(
        key="month_energy",
        emeter_key="month",
        translation_key="month_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    ),
    TapoCloudSensorDescription(
        key="signal_strength",
        info_key="rssi",
        translation_key="signal_strength",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[tuple[str, str]] = set()

    @callback
    def _sync_entities() -> None:
        # Per reading, not per device: a plug that is offline at startup, or
        # whose first reply lacks some readings, gains the missing sensors
        # as soon as they show up.
        new_entities: list[SensorEntity] = []
        for device_id, device in (coordinator.data or {}).items():
            for description in SENSOR_DESCRIPTIONS:
                key = (device_id, description.key)
                if key in known or _reading(device, description) is None:
                    continue
                known.add(key)
                new_entities.append(
                    TapoCloudSensor(coordinator, device_id, description)
                )
        if new_entities:
            async_add_entities(new_entities)

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudSensor(TapoCloudEntity, SensorEntity):
    """One reading of a device."""

    entity_description: TapoCloudSensorDescription

    def __init__(
        self,
        coordinator: TapoCloudCoordinator,
        device_id: str,
        description: TapoCloudSensorDescription,
    ) -> None:
        super().__init__(coordinator, device_id)
        self.entity_description = description
        self._attr_unique_id = f"{device_id}_{description.key}"

    @property
    def native_value(self) -> float | None:
        device = self.device
        if device is None:
            return None
        return _reading(device, self.entity_description)
