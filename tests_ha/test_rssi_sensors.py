"""A reported RSSI of 0 means no link, so those sensors read unknown (#648).

The firmware uses 0 as the placeholder in ``rpt_connect_status`` and the
base-station/Spino status when BLE, Wi-Fi or mobile data is not connected.
Rendering it as 0 dBm claims a stronger signal than a real connection.
"""

import pytest
from battery_support import make_mower, platform_entities
from homeassistant.core import HomeAssistant
from pymammotion.data.model.device import PoolCleanerDevice, RTKBaseStationDevice

from custom_components.mammotion import sensor as sensor_platform
from custom_components.mammotion.coordinator import (
    MammotionRTKCoordinator,
    MammotionSpinoCoordinator,
)


def _sensor_mower(hass: HomeAssistant, name: str):
    """``make_mower`` plus what the sensor platform's registry pass reads."""
    mower = make_mower(name)
    mower.error_coordinator.unique_name = name
    mower.reporting_coordinator.hass = hass
    return mower


@pytest.mark.regression
async def test_mower_rssi_sensors_report_unknown_for_zero(hass: HomeAssistant) -> None:
    """Absent BLE, Wi-Fi and mobile links must not claim 0 dBm."""
    mower = _sensor_mower(hass, "Luba-VS1000001")
    connect = mower.reporting_coordinator.data.report_data.connect
    connect.ble_rssi = 0
    connect.wifi_rssi = 0
    connect.mnet_rssi = 0

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["ble_rssi"].native_value is None
    assert entities["wifi_rssi"].native_value is None
    assert entities["mnet_rssi"].native_value is None


async def test_mower_rssi_sensors_keep_real_values(hass: HomeAssistant) -> None:
    """A negative dBm reading is still reported as-is."""
    mower = _sensor_mower(hass, "Luba-VS1000001")
    connect = mower.reporting_coordinator.data.report_data.connect
    connect.ble_rssi = -52
    connect.wifi_rssi = -61
    connect.mnet_rssi = -88

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["ble_rssi"].native_value == -52
    assert entities["wifi_rssi"].native_value == -61
    assert entities["mnet_rssi"].native_value == -88


def _rtk_entity(wifi_rssi: int) -> sensor_platform.MammotionRTKSensorEntity:
    device = RTKBaseStationDevice()
    device.wifi_rssi = wifi_rssi
    description = next(
        d for d in sensor_platform.RTK_SENSOR_TYPES if d.key == "rtk_wifi_rssi"
    )
    coordinator = MammotionRTKCoordinator.__new__(MammotionRTKCoordinator)
    coordinator.unique_name = "RTK-TEST"
    coordinator.data = device
    return sensor_platform.MammotionRTKSensorEntity(coordinator, description)


def test_rtk_wifi_rssi_reports_unknown_for_zero() -> None:
    """A base station without Wi-Fi reports unknown, not 0 dBm."""
    assert _rtk_entity(0).native_value is None
    assert _rtk_entity(-64).native_value == -64


def _spino_entities(ble_rssi: int, wifi_rssi: int) -> dict[str, object]:
    device = PoolCleanerDevice()
    device.pool_state.ble_rssi = ble_rssi
    device.pool_state.wifi_rssi = wifi_rssi
    coordinator = MammotionSpinoCoordinator.__new__(MammotionSpinoCoordinator)
    coordinator.unique_name = "Spino-TEST"
    coordinator.data = device
    return {
        d.key: sensor_platform.MammotionSpinoSensorEntity(coordinator, d).native_value
        for d in sensor_platform.SPINO_SENSOR_TYPES
        if d.key in ("spino_ble_rssi", "spino_wifi_rssi")
    }


def test_spino_rssi_sensors_report_unknown_for_zero() -> None:
    """The Spino entities follow the same rule as the mower and base station."""
    assert _spino_entities(0, 0) == {
        "spino_ble_rssi": None,
        "spino_wifi_rssi": None,
    }
    assert _spino_entities(-48, -70) == {
        "spino_ble_rssi": -48,
        "spino_wifi_rssi": -70,
    }
