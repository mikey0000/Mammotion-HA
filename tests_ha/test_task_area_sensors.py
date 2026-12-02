"""The per-zone "Task area" sensors of the running job.

From a real Luba 3 (Luba-VAME9R5S): idle on the dock (``sys_status`` 11, no
breakpoint) it sent the task-area buffer ``[3, 0, 1, 1, 2]`` — zone hash ``1``,
the device's "no zone" placeholder — and a "Task area path" sensor appeared.
"""

import json
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from area_rename_support import (
    AREA_HASH,
    DEVICE_AREA_NAME,
    ECHOED_NAME,
    AreaRenameRig,
    add_synced_sensors,
    make_area_rename_rig,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pymammotion.data.model.device import MowingDevice
from pymammotion.data.model.enums import TaskAreaStatus
from pymammotion.data.model.hash_list import AreaHashNameList, FrameList
from pymammotion.utility.constant import WorkMode

from custom_components.mammotion.coordinator import MammotionReportUpdateCoordinator
from custom_components.mammotion.sensor import (
    async_add_task_area_entities,
    async_remove_orphaned_task_area_entities,
)

_ROOT = Path(__file__).parent.parent / "custom_components" / "mammotion"
_DEVICE = "Luba-VAME9R5S"
_ZONE = 8377881458226819852
_PATH = 950717014274746940


def _coordinator(
    hass: HomeAssistant,
    *,
    sys_status: WorkMode = WorkMode.MODE_WORKING,
    bp_info: int = 0,
    zones: dict[int, TaskAreaStatus] | None = None,
) -> MammotionReportUpdateCoordinator:
    coordinator = MammotionReportUpdateCoordinator.__new__(
        MammotionReportUpdateCoordinator
    )
    coordinator.hass = hass
    coordinator.unique_name = _DEVICE
    coordinator.device_name = _DEVICE
    device = MowingDevice()
    device.map.area = {_ZONE: FrameList()}
    device.map.area_name = [AreaHashNameList(name="Framsida 1", hash=_ZONE)]
    device.map.path = {_PATH: FrameList()}
    device.report_data.dev.sys_status = sys_status.value
    device.report_data.work.bp_info = bp_info
    zones = {_ZONE: TaskAreaStatus.MOWING} if zones is None else zones
    device.events.work_tasks_event.hash_area_map = dict(zones)
    device.events.work_tasks_event.ids = list(zones)
    coordinator.data = device
    return coordinator


def _sync(
    coordinator: MammotionReportUpdateCoordinator, state: dict[str, Any]
) -> MagicMock:
    add = MagicMock()
    async_add_task_area_entities(coordinator, state["added"], state["entities"], add)
    return add


def _state() -> dict[str, Any]:
    return {"added": set(), "entities": {}}


def _added(add: MagicMock) -> list[Any]:
    return [entity for call in add.call_args_list for entity in call.args[0]]


class TestAreaName:
    """A hash names its area, else a mow-path segment, else nothing known."""

    async def test_an_area_hash_is_named(self, hass: HomeAssistant) -> None:
        """An area's name is the one the app shows."""
        assert _coordinator(hass).get_area_entity_name(_ZONE) == "Framsida 1"

    async def test_a_path_hash_is_the_path(self, hass: HomeAssistant) -> None:
        """A hash in the map's paths is a mow-path segment, as the work zone can be."""
        assert _coordinator(hass).get_area_entity_name(_PATH) == "path"

    async def test_an_unmatched_hash_is_unknown(self, hass: HomeAssistant) -> None:
        """Any hash that was not an area used to be called "path", matched or not."""
        assert _coordinator(hass).get_area_entity_name(1234) == "unknown"

    async def test_an_area_known_only_by_name_is_named(
        self, hass: HomeAssistant
    ) -> None:
        """Over MQTT the map fetch can stop at the area names, leaving no area frames."""
        coordinator = _coordinator(hass)
        coordinator.data.map.area = {}

        assert coordinator.get_area_entity_name(_ZONE) == "Framsida 1"


class TestActiveJob:
    """Zone sensors exist only while a job is running, paused or resumable."""

    @pytest.mark.parametrize(
        ("sys_status", "bp_info"),
        [
            (WorkMode.MODE_WORKING, 0),
            (WorkMode.MODE_PAUSE, 1),
            (WorkMode.MODE_RETURNING, 0),
            (WorkMode.MODE_CHARGING_PAUSE, 8),
            (WorkMode.MODE_READY, 1),
        ],
    )
    async def test_a_job_shows_its_zones(
        self, hass: HomeAssistant, sys_status: WorkMode, bp_info: int
    ) -> None:
        """Mowing, paused, heading home, charging mid-job or ready to resume."""
        add = _sync(
            _coordinator(hass, sys_status=sys_status, bp_info=bp_info), _state()
        )

        (entity,) = _added(add)
        assert entity.translation_placeholders == {"name": "Framsida 1"}
        assert entity.native_value == "mowing"

    @pytest.mark.parametrize("bp_info", [0, -1])
    async def test_an_idle_mower_shows_no_zones(
        self, hass: HomeAssistant, bp_info: int
    ) -> None:
        """Idle on the dock the mower still reports its last task's zones."""
        add = _sync(
            _coordinator(hass, sys_status=WorkMode.MODE_READY, bp_info=bp_info),
            _state(),
        )

        add.assert_not_called()

    async def test_the_zones_go_when_the_job_ends(
        self, hass: HomeAssistant, entity_registry: er.EntityRegistry
    ) -> None:
        """Out of a job the sensors are removed, though the zones are still reported."""
        coordinator = _coordinator(hass)
        state = _state()
        _sync(coordinator, state)
        entity_registry.async_get_or_create(
            "sensor", "mammotion", f"{_DEVICE}_{_ZONE}_task_area"
        )

        coordinator.data.report_data.dev.sys_status = WorkMode.MODE_READY.value
        _sync(coordinator, state)

        assert state == _state()
        assert (
            entity_registry.async_get_entity_id(
                "sensor", "mammotion", f"{_DEVICE}_{_ZONE}_task_area"
            )
            is None
        )


class TestUnknownZone:
    """A zone the map does not name, or a status the library does not model."""

    async def test_an_unmatched_zone_is_named_unknown(
        self, hass: HomeAssistant
    ) -> None:
        """It was named "path", and kept that name once the map had loaded."""
        coordinator = _coordinator(hass)
        coordinator.data.map.area = {}
        coordinator.data.map.area_name = []
        state = _state()

        (entity,) = _added(_sync(coordinator, state))
        assert entity.translation_placeholders == {"name": "unknown"}

        coordinator.data.map.area = {_ZONE: FrameList()}
        coordinator.data.map.area_name = [
            AreaHashNameList(name="Framsida 1", hash=_ZONE)
        ]
        _sync(coordinator, state)

        assert entity.translation_placeholders == {"name": "Framsida 1"}

    async def test_an_unmodelled_status_is_unknown(self, hass: HomeAssistant) -> None:
        """A status newer firmware sends is shown as an option, not an invalid state."""
        coordinator = _coordinator(hass, zones={_ZONE: TaskAreaStatus(7)})

        (entity,) = _added(_sync(coordinator, _state()))

        assert entity.native_value == "unknown"
        assert entity.native_value in entity.options


async def test_a_previous_sessions_zone_sensor_is_removed_at_setup(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """The phantom zone-1 sensor outlived restarts: only a live sync removed sensors."""
    coordinator = _coordinator(hass)
    for unique_id in (
        f"{_DEVICE}_1_task_area",
        f"{_DEVICE}_{_ZONE}_task_area",
        "Luba-OTHER_1_task_area",
    ):
        entity_registry.async_get_or_create("sensor", "mammotion", unique_id)

    async_remove_orphaned_task_area_entities(coordinator)

    def _exists(unique_id: str) -> bool:
        return (
            entity_registry.async_get_entity_id("sensor", "mammotion", unique_id)
            is not None
        )

    assert not _exists(f"{_DEVICE}_1_task_area")
    assert _exists(f"{_DEVICE}_{_ZONE}_task_area")
    assert _exists("Luba-OTHER_1_task_area")


async def _mowing_zone_rig(hass: HomeAssistant, area_name: str) -> AreaRenameRig:
    """Build a mower mowing the one zone, which the device calls *area_name*."""
    device = MowingDevice()
    device.map.area = {AREA_HASH: FrameList()}
    device.map.area_name = [AreaHashNameList(name=area_name, hash=AREA_HASH)]
    device.report_data.dev.sys_status = WorkMode.MODE_WORKING.value
    device.events.work_tasks_event.hash_area_map = {AREA_HASH: TaskAreaStatus.MOWING}
    device.events.work_tasks_event.ids = [AREA_HASH]
    return await make_area_rename_rig(hass, device)


@pytest.fixture
async def renamed_zone_rig(hass: HomeAssistant) -> AsyncIterator[AreaRenameRig]:
    """Build a mower mowing the zone the user renamed; shut its coordinator down after."""
    rig = await _mowing_zone_rig(hass, DEVICE_AREA_NAME)
    yield rig
    await rig.coordinator.async_shutdown()


@pytest.fixture
async def unnamed_zone_rig(hass: HomeAssistant) -> AsyncIterator[AreaRenameRig]:
    """Build a mower mowing a zone the device never named."""
    rig = await _mowing_zone_rig(hass, "")
    yield rig
    await rig.coordinator.async_shutdown()


def _zone_sync(rig: AreaRenameRig) -> partial[None]:
    return partial(async_add_task_area_entities, rig.coordinator, set(), {})


@pytest.mark.regression
async def test_a_zone_sensor_follows_its_area_when_the_mower_renames_it(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    renamed_zone_rig: AreaRenameRig,
) -> None:
    """The sensor's placeholders followed the rename but its cached name did not.

    ``update_name`` wrote ``_attr_translation_placeholders``, which clears only the
    cached placeholders; Home Assistant kept rendering the cached ``Entity.name``,
    so the registry's ``original_name`` stayed on the area's old name.  The echoed
    name already starts with "Area", so only the "Task" word is added.
    """
    (entity,) = await add_synced_sensors(
        hass, renamed_zone_rig, _zone_sync(renamed_zone_rig)
    )
    assert entity_registry.async_get(entity.entity_id).original_name == (
        f"Task area {DEVICE_AREA_NAME}"
    ), "premise: the sensor starts on the area's old name"

    await renamed_zone_rig.receive_echo()
    await hass.async_block_till_done()

    assert entity_registry.async_get(entity.entity_id).original_name == (
        f"Task {ECHOED_NAME}"
    )


@pytest.mark.regression
@pytest.mark.parametrize(
    ("language", "expected"),
    [
        pytest.param("en", "Task Area 1", id="en"),
        pytest.param("de", "Aufgabe Area 1", id="de"),
    ],
)
async def test_an_unnamed_zone_sensor_does_not_repeat_area(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    unnamed_zone_rig: AreaRenameRig,
    language: str,
    expected: str,
) -> None:
    """It read "Task area Area 1", prefixing pymammotion's own "Area 1" label."""
    hass.config.language = language

    (entity,) = await add_synced_sensors(
        hass, unnamed_zone_rig, _zone_sync(unnamed_zone_rig)
    )

    assert entity_registry.async_get(entity.entity_id).original_name == expected


async def test_a_zone_sensor_named_mid_job_regains_the_full_prefix(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    unnamed_zone_rig: AreaRenameRig,
) -> None:
    """The device naming the zone swaps "Task Area 1" for "Task area Orchard"."""
    (entity,) = await add_synced_sensors(
        hass, unnamed_zone_rig, _zone_sync(unnamed_zone_rig)
    )
    coordinator = unnamed_zone_rig.coordinator

    coordinator.data.map.area_name = [AreaHashNameList(name="Orchard", hash=AREA_HASH)]
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert entity_registry.async_get(entity.entity_id).original_name == (
        "Task area Orchard"
    )


@pytest.mark.parametrize(
    "path",
    [_ROOT / "strings.json", *sorted((_ROOT / "translations").glob("*.json"))],
    ids=lambda path: path.name,
)
def test_every_locale_translates_every_zone_status(path: Path) -> None:
    """The name carries the zone's name; every status is translated."""
    entry = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"][
        "task_area_status"
    ]
    assert "{name}" in entry["name"]
    assert set(entry["state"]) == {status.name.lower() for status in TaskAreaStatus}


@pytest.mark.parametrize(
    "path",
    [_ROOT / "strings.json", *sorted((_ROOT / "translations").glob("*.json"))],
    ids=lambda path: path.name,
)
def test_every_locale_has_the_short_zone_name(path: Path) -> None:
    """The variant for "Area …" names carries the name and the same statuses."""
    sensors = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]
    entry = sensors["task_area_status_short"]
    assert entry["name"].replace("{name}", "{n}") == (
        sensors["running_task_unnamed"]["name"]
    ), "the short form is the locale's task word, without the area word"
    assert entry["state"] == sensors["task_area_status"]["state"]


def test_the_short_zone_name_shows_the_same_icons() -> None:
    """The frontend picks state icons by translation key, so both keys need them."""
    icons = json.loads((_ROOT / "icons.json").read_text(encoding="utf-8"))
    sensors = icons["entity"]["sensor"]
    assert sensors["task_area_status_short"] == sensors["task_area_status"]


def test_every_zone_status_has_an_icon() -> None:
    """Every status the sensor can show has its own icon."""
    icons = json.loads((_ROOT / "icons.json").read_text(encoding="utf-8"))
    entry = icons["entity"]["sensor"]["task_area_status"]
    assert set(entry["state"]) == {status.name.lower() for status in TaskAreaStatus}
