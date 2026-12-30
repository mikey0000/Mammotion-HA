"""What the lawn mower entity shows for each work mode the mower can report.

A fault shows as an error, so it can be notified on.  A mower that is neither
working nor paused is docked when it is on the charger and idle when it is not,
whatever else it is busy with.  Only a mode that says nothing about the mower's
activity leaves the state unknown.
"""

import pytest
from homeassistant.components.lawn_mower import LawnMowerActivity
from pymammotion.data.model.device_config import OperationSettings
from pymammotion.utility.constant.device_constant import WorkMode

from tests_ha.job_service_support import make_mower_entity


def _activity(mode: int, charge_state: int) -> LawnMowerActivity | None:
    """Return what the real lawn mower entity shows for a mower in *mode*."""
    entity = make_mower_entity(OperationSettings())
    entity.coordinator.data.report_data.dev.sys_status = mode
    entity.coordinator.data.report_data.dev.charge_state = charge_state
    return entity.activity


@pytest.mark.parametrize(
    ("mode", "charge_state", "expected"),
    [
        (WorkMode.MODE_READY, 0, LawnMowerActivity.IDLE),
        (WorkMode.MODE_READY, 1, LawnMowerActivity.DOCKED),
        (WorkMode.MODE_PAUSE, 0, LawnMowerActivity.PAUSED),
        (WorkMode.MODE_CHARGING_PAUSE, 1, LawnMowerActivity.PAUSED),
        (WorkMode.MODE_WORKING, 0, LawnMowerActivity.MOWING),
        (WorkMode.MODE_RETURNING, 0, LawnMowerActivity.RETURNING),
        (WorkMode.MODE_LOCK, 0, LawnMowerActivity.ERROR),
    ],
)
def test_activity_maps_the_work_mode(
    mode: WorkMode, charge_state: int, expected: LawnMowerActivity
) -> None:
    """The modes of a job, and the two places a ready mower can stand."""
    assert _activity(mode, charge_state) == expected


@pytest.mark.regression
@pytest.mark.parametrize(
    ("mode", "charge_state", "expected"),
    [
        (WorkMode.MODE_SYSTEM_ERROR, 0, LawnMowerActivity.ERROR),
        (WorkMode.MODE_LOCATION_ERROR, 0, LawnMowerActivity.ERROR),
        (WorkMode.MODE_OTA_UPGRADE_FAIL, 1, LawnMowerActivity.ERROR),
        (WorkMode.MODE_MANUAL_MOWING, 0, LawnMowerActivity.MOWING),
        (WorkMode.MODE_CHARGING, 0, LawnMowerActivity.DOCKED),
        (WorkMode.MODE_SLEEPING, 1, LawnMowerActivity.DOCKED),
        (WorkMode.MODE_SLEEPING, 0, LawnMowerActivity.IDLE),
        (WorkMode.MODE_UPDATING, 1, LawnMowerActivity.DOCKED),
        (WorkMode.MODE_JOB_DRAW, 0, LawnMowerActivity.IDLE),
    ],
)
def test_a_mode_outside_a_job_still_has_an_activity(
    mode: WorkMode, charge_state: int, expected: LawnMowerActivity
) -> None:
    """All of these showed as unknown, faults included."""
    assert _activity(mode, charge_state) == expected


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(WorkMode.MODE_NOT_ACTIVE, id="nothing reported yet"),
        pytest.param(WorkMode.MODE_OFFLINE, id="offline"),
        pytest.param(WorkMode.MODE_POWER_OFF, id="powered off"),
        pytest.param(999, id="a mode the library does not know"),
    ],
)
def test_a_mode_without_an_activity_is_unknown(mode: int) -> None:
    """A guess here would be worse than unknown, on the charger or off it."""
    assert _activity(mode, 1) is None
