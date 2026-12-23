"""Start, dock, pause and stop: each one takes effect, has nothing to do, or raises.

An action is met without a command when the mower is already where the action would
bring it: docking while it is docked or on its way, pausing or stopping while it
stands still.  In any other mode the mower cannot act from, the action raises and
names the mode.  Dock and pause also wait for the mower to report the change, so a
command that was sent and ignored does not pass for one that worked.
"""

from collections.abc import Awaitable, Callable

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from job_service_support import call_start_mow, make_mower_entity
from pymammotion.data.model.device_config import OperationSettings
from pymammotion.utility.constant.device_constant import WorkMode

from custom_components.mammotion import lawn_mower as lawn_mower_platform
from custom_components.mammotion.lawn_mower import MammotionLawnMowerEntity

type Action = Callable[[MammotionLawnMowerEntity], Awaitable[None]]

_START: Action = MammotionLawnMowerEntity.async_start_mowing
_DOCK: Action = MammotionLawnMowerEntity.async_dock
_PAUSE: Action = MammotionLawnMowerEntity.async_pause
_STOP: Action = MammotionLawnMowerEntity.async_stop


def _off_the_dock(
    mode: WorkMode, responses: dict[str, WorkMode] | None = None
) -> MammotionLawnMowerEntity:
    """Return the mower entity over a mower standing on the lawn in *mode*."""
    entity = make_mower_entity(OperationSettings(), mode=mode, responses=responses)
    entity.coordinator.data.report_data.dev.charge_state = 0
    return entity


@pytest.mark.regression
async def test_docking_a_returning_mower_leaves_it_on_its_way() -> None:
    """Dock cancelled a return under way, so a second dock request left the mower on the lawn."""
    entity = _off_the_dock(WorkMode.MODE_RETURNING)

    await entity.async_dock()

    assert entity.coordinator.sent == []


@pytest.mark.regression
async def test_start_continues_an_unfinished_job_from_the_dock() -> None:
    """The start command was called with the reply name as its priority and raised a TypeError."""
    entity = make_mower_entity(OperationSettings(), bp_info=1)

    await entity.async_start_mowing()

    assert entity.coordinator.sent == ["query_generate_route_information", "start_job"]


@pytest.mark.regression
@pytest.mark.parametrize(
    ("action", "mode"),
    [
        pytest.param(_START, WorkMode.MODE_LOCK, id="start a locked mower"),
        pytest.param(_START, WorkMode.MODE_SLEEPING, id="start a sleeping mower"),
        pytest.param(_DOCK, WorkMode.MODE_LOCK, id="dock a locked mower"),
        pytest.param(_PAUSE, WorkMode.MODE_MANUAL_MOWING, id="pause manual mowing"),
        pytest.param(_STOP, WorkMode.MODE_MANUAL_MOWING, id="stop manual mowing"),
    ],
)
async def test_an_action_the_mode_rules_out_is_refused(
    action: Action, mode: WorkMode
) -> None:
    """These sent nothing and still reported success."""
    entity = _off_the_dock(mode)

    with pytest.raises(ServiceValidationError) as raised:
        await action(entity)

    assert raised.value.translation_key == "refused_in_mode"
    assert entity.coordinator.sent == []


async def test_a_refusal_names_the_mode_in_plain_words() -> None:
    """The user reads the mode in the error, not the library's constant."""
    entity = _off_the_dock(WorkMode.MODE_LOCATION_ERROR)

    with pytest.raises(ServiceValidationError) as raised:
        await entity.async_dock()

    assert raised.value.translation_placeholders == {
        "device_name": "Luba-VA123456",
        "mode": "location error",
    }


@pytest.mark.regression
@pytest.mark.parametrize(
    ("mode", "responses", "sent"),
    [
        pytest.param(WorkMode.MODE_PAUSE, {}, [], id="paused"),
        pytest.param(
            WorkMode.MODE_RETURNING,
            {"cancel_return_to_dock": WorkMode.MODE_PAUSE},
            ["cancel_return_to_dock"],
            id="returning",
        ),
    ],
)
async def test_start_without_a_job_to_resume_says_so(
    mode: WorkMode, responses: dict[str, WorkMode], sent: list[str]
) -> None:
    """A mower paused without an unfinished job stayed put while start reported success."""
    entity = _off_the_dock(mode, responses)

    with pytest.raises(ServiceValidationError) as raised:
        await entity.async_start_mowing()

    assert raised.value.translation_key == "no_job_to_resume"
    assert entity.coordinator.sent == sent


@pytest.mark.regression
async def test_a_new_job_replaces_one_held_on_a_paused_return() -> None:
    """Start with areas did nothing there, although the job can be ended from that mode."""
    entity = make_mower_entity(
        OperationSettings(),
        mode=WorkMode.MODE_CHARGING_PAUSE,
        bp_info=1,
        responses={"cancel_job": WorkMode.MODE_READY},
    )

    await call_start_mow(entity, areas=["switch.area_front"])

    assert entity.coordinator.sent == [
        "cancel_job",
        "plan_route in MODE_READY",
        "start_job",
    ]


@pytest.mark.parametrize(
    ("action", "mode"),
    [
        pytest.param(_PAUSE, WorkMode.MODE_READY, id="pause an idle mower"),
        pytest.param(_PAUSE, WorkMode.MODE_PAUSE, id="pause a paused job"),
        pytest.param(_PAUSE, WorkMode.MODE_CHARGING_PAUSE, id="pause a paused return"),
        pytest.param(_PAUSE, WorkMode.MODE_SLEEPING, id="pause a sleeping mower"),
        pytest.param(_STOP, WorkMode.MODE_READY, id="stop an idle mower"),
        pytest.param(_STOP, WorkMode.MODE_SLEEPING, id="stop a sleeping mower"),
    ],
)
async def test_an_action_already_met_sends_nothing(
    action: Action, mode: WorkMode
) -> None:
    """An automation may pause or stop a mower that is not mowing without an error."""
    entity = _off_the_dock(mode)

    await action(entity)

    assert entity.coordinator.sent == []


async def test_docking_a_docked_mower_sends_nothing() -> None:
    """A mower on the charger is where dock would bring it, whatever its mode."""
    entity = make_mower_entity(OperationSettings(), mode=WorkMode.MODE_SLEEPING)

    await entity.async_dock()

    assert entity.coordinator.sent == []


@pytest.mark.parametrize(
    ("action", "mode", "responses", "sent"),
    [
        pytest.param(
            _DOCK,
            WorkMode.MODE_WORKING,
            {"return_to_dock": WorkMode.MODE_RETURNING},
            ["pause_execute_task", "return_to_dock"],
            id="dock while mowing",
        ),
        pytest.param(
            _DOCK,
            WorkMode.MODE_CHARGING_PAUSE,
            {"return_to_dock": WorkMode.MODE_RETURNING},
            ["return_to_dock"],
            id="dock from a paused return",
        ),
        pytest.param(
            _PAUSE,
            WorkMode.MODE_WORKING,
            {"pause_execute_task": WorkMode.MODE_PAUSE},
            ["pause_execute_task"],
            id="pause while mowing",
        ),
        pytest.param(
            _PAUSE,
            WorkMode.MODE_RETURNING,
            {"cancel_return_to_dock": WorkMode.MODE_CHARGING_PAUSE},
            ["cancel_return_to_dock"],
            id="pause while returning",
        ),
    ],
)
async def test_an_action_ends_once_the_mower_reports_the_change(
    action: Action, mode: WorkMode, responses: dict[str, WorkMode], sent: list[str]
) -> None:
    """The action returns on the mower's own report, with every command sent once."""
    entity = _off_the_dock(mode, responses)

    await action(entity)

    assert entity.coordinator.sent == sent


@pytest.mark.regression
@pytest.mark.parametrize("action", [_DOCK, _PAUSE], ids=["dock", "pause"])
async def test_a_command_the_mower_ignores_is_unconfirmed(
    action: Action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mower mowed on while dock and pause reported success; the snapshot still goes out."""
    monkeypatch.setattr(lawn_mower_platform, "_MODE_WAIT_TIMEOUT", 0)
    entity = _off_the_dock(WorkMode.MODE_WORKING)

    with pytest.raises(HomeAssistantError) as raised:
        await action(entity)

    assert raised.value.translation_key == "command_unconfirmed"
    entity.coordinator.async_request_report_snapshot.assert_awaited_once_with()


async def test_dock_acts_on_a_fresh_state() -> None:
    """A job started elsewhere may not have shown yet: dock then has to pause it first."""
    entity = _off_the_dock(
        WorkMode.MODE_READY, {"return_to_dock": WorkMode.MODE_RETURNING}
    )

    async def fresh_report(*, wait: bool) -> None:
        assert wait
        entity.coordinator.data.report_data.dev.sys_status = WorkMode.MODE_WORKING

    entity.coordinator.async_ensure_fresh_state.side_effect = fresh_report

    await entity.async_dock()

    assert entity.coordinator.sent == ["pause_execute_task", "return_to_dock"]
