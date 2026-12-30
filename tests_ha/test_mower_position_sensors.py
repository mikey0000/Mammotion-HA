"""The mower Latitude/Longitude sensors follow the live position (#969).

``location.RTK`` is the fixed RTK base-station / map origin (radians), kept
constant by ``systemUpdateBuf`` type 1.  The mower's own position is computed
from each report's local offsets into ``location.device`` (degrees), which is
what the device tracker publishes.  Reading ``location.RTK`` left the sensors
frozen at the dock while the mower moved.
"""

import math

import pytest
from battery_support import make_mower, platform_entities
from homeassistant.core import HomeAssistant

from custom_components.mammotion import sensor as sensor_platform


def _sensor_mower(hass: HomeAssistant, name: str):
    """``make_mower`` plus what the sensor platform's registry pass reads."""
    mower = make_mower(name)
    mower.error_coordinator.unique_name = name
    mower.reporting_coordinator.hass = hass
    return mower


@pytest.mark.regression
async def test_latitude_longitude_report_the_mower_position(
    hass: HomeAssistant,
) -> None:
    """A mower away from its RTK origin must report its live coordinates."""
    mower = _sensor_mower(hass, "Luba-VA7TETM3")
    location = mower.reporting_coordinator.data.location
    location.RTK.latitude = math.radians(38.662116)
    location.RTK.longitude = math.radians(-76.733377)
    location.device.latitude = 38.661608
    location.device.longitude = -76.733102

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["rtk_latitude"].native_value == pytest.approx(38.661608)
    assert entities["rtk_longitude"].native_value == pytest.approx(-76.733102)


async def test_latitude_longitude_are_in_degrees(hass: HomeAssistant) -> None:
    """``location.device`` is already in degrees; do not convert it as radians."""
    mower = _sensor_mower(hass, "Luba-VA7TETM3")
    location = mower.reporting_coordinator.data.location
    location.device.latitude = 38.661608
    location.device.longitude = -76.733102

    entities = await platform_entities(sensor_platform, mower, hass)

    assert entities["rtk_latitude"].native_value == pytest.approx(38.661608)
    assert entities["rtk_longitude"].native_value == pytest.approx(-76.733102)
