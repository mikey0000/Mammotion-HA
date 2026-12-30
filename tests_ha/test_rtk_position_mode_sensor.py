"""Position mode is the correction source, not the RTK fix quality.

``rtk_status`` in the base-station info is the receiver's NMEA fix quality (what
PyMammotion decodes with ``RTKStatus``).  The correction channel lives in
``rtk_switch`` on the base station and in ``rpt_rtk.mqtt_rtk_info.rtk_switch`` on
the mower.  Decoding fix quality with ``RTKPositionMode`` reported "Antenna Over
Internet" for a single fix even while the app was on datalink (#858, #893).
"""

import pytest
from battery_support import make_mower, platform_entities
from homeassistant.core import HomeAssistant
from pymammotion.data.model.device import RTKBaseStationDevice

from custom_components.mammotion import sensor as sensor_platform
from custom_components.mammotion.coordinator import MammotionRTKCoordinator

_SWITCHES = [
    ("RTK_USED_LORA", 0, "rtk_over_datalink"),
    ("RTK_USED_INTERNET", 1, "rtk_over_internet"),
    ("RTK_USED_NRTK", 2, "inavi_net_rtk"),
    ("RTK_USED_NRTK_BOX", 3, "inavi_rtk_box"),
]
_MOWER_CASES = [pytest.param(name, state, id=name) for name, _, state in _SWITCHES]


def _sensor_mower(hass: HomeAssistant, name: str):
    """``make_mower`` plus what the sensor platform's registry pass reads."""
    mower = make_mower(name)
    mower.error_coordinator.unique_name = name
    mower.reporting_coordinator.hass = hass
    return mower


@pytest.mark.regression
async def test_mower_position_mode_ignores_fix_quality(hass: HomeAssistant) -> None:
    """A single fix while on datalink must not read as RTK over internet."""
    mower = _sensor_mower(hass, "Luba-VS1000001")
    data = mower.reporting_coordinator.data
    data.report_data.basestation_info.rtk_status = 1
    data.report_data.rtk.mqtt_rtk_info.rtk_switch = "RTK_USED_LORA"

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["position_mode"].native_value == "rtk_over_datalink"


@pytest.mark.parametrize(("switch", "expected"), _MOWER_CASES)
async def test_mower_position_mode_reads_the_correction_switch(
    hass: HomeAssistant, switch: str, expected: str
) -> None:
    """Every correction source maps to the matching translated state."""
    mower = _sensor_mower(hass, "Luba-VS1000001")
    data = mower.reporting_coordinator.data
    data.report_data.basestation_info.rtk_status = 4
    data.report_data.rtk.mqtt_rtk_info.rtk_switch = switch

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["position_mode"].native_value == expected


async def test_mower_position_mode_unknown_switch(hass: HomeAssistant) -> None:
    """An unmodelled switch value falls back to the translated unknown state."""
    mower = _sensor_mower(hass, "Luba-VS1000001")
    mower.reporting_coordinator.data.report_data.rtk.mqtt_rtk_info.rtk_switch = (
        "RTK_USED_FUTURE"
    )

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["position_mode"].native_value == "unknown"


def _rtk_entity(
    device: RTKBaseStationDevice,
) -> sensor_platform.MammotionRTKSensorEntity:
    description = next(
        d for d in sensor_platform.RTK_SENSOR_TYPES if d.key == "position_mode"
    )
    coordinator = MammotionRTKCoordinator.__new__(MammotionRTKCoordinator)
    coordinator.unique_name = "RTK-TEST"
    coordinator.data = device
    return sensor_platform.MammotionRTKSensorEntity(coordinator, description)


@pytest.mark.regression
@pytest.mark.parametrize(
    ("value", "expected"),
    [pytest.param(value, state, id=name) for name, value, state in _SWITCHES],
)
def test_base_station_position_mode_reads_rtk_switch(value: int, expected: str) -> None:
    """The base station's position mode comes from ``rtk_switch`` too."""
    device = RTKBaseStationDevice()
    device.rtk_status = 1
    device.rtk_switch = value

    assert _rtk_entity(device).native_value == expected
