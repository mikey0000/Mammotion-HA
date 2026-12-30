"""Mammotion Lawn Mower."""

from __future__ import annotations

from collections.abc import Awaitable
from copy import copy
from datetime import time
from typing import Any, cast

import voluptuous as vol
from homeassistant.components.lawn_mower import DOMAIN as LAWN_MOWER_DOMAIN
from homeassistant.components.lawn_mower import (
    LawnMowerActivity,
    LawnMowerEntity,
    LawnMowerEntityFeature,
)
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import service
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from pymammotion.data.model.device import MowingDevice
from pymammotion.data.model.mowing_modes import BorderPatrolMode, ObstacleLapsMode
from pymammotion.data.model.report_info import DeviceData, ReportData
from pymammotion.http.model.product_params import WorkSettingCode
from pymammotion.messaging.command_queue import Priority
from pymammotion.utility.constant.device_constant import WorkMode, device_mode
from pymammotion.utility.constant.device_enums import BreakPointReason
from pymammotion.utility.constant.poll_policy import MOWING_ACTIVE_MODES
from pymammotion.utility.device_type import DeviceType

from . import MammotionConfigEntry
from .const import COMMAND_EXCEPTIONS, DOMAIN, LOGGER
from .coordinator import MammotionReportUpdateCoordinator
from .entity import MammotionBaseEntity, supports_grass_collection
from .services import _in_enum, check_auto_laps

#: Home Assistant 2026.10 added the lawn mower stop action and the idle activity.
HAS_STOP_AND_IDLE = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 10)

SERVICE_START_MOWING = "start_mow"
SERVICE_MODIFY_RUNNING_JOB = "modify_running_job"
SERVICE_PLAN_ROUTE = "plan_route"
SERVICE_CANCEL_JOB = "cancel_job"
SERVICE_START_STOP_BLADES = "start_stop_blades"
SERVICE_SET_NON_WORK_HOURS = "set_non_work_hours"
SERVICE_RESET_BLADE_TIME = "reset_blade_time"
SERVICE_SET_BLADE_WARNING_TIME = "set_blade_warning_time"
SERVICE_SET_BLADE_HEIGHT = "set_blade_height"

# Grass-collection point editing.  Services rather than buttons: a point is
# recorded at the mower's current position, so they are only useful driven in
# sequence against a mower that already has a map.
SERVICE_START_DUMP_POINT_SETUP = "start_dump_point_setup"
SERVICE_ADD_DUMP_POINT = "add_dump_point"
SERVICE_UNDO_DUMP_POINT = "undo_dump_point"
SERVICE_FINISH_DUMP_POINT_SETUP = "finish_dump_point_setup"
SERVICE_FINISH_OUTSIDE_DUMP_POINT = "finish_outside_dump_point"

#: Removed from the job services but still accepted, and ignored, so existing
#: automations keep running; it never reached the mower.
_RETIRED_JOB_FIELD = "rain_tactics"
_RETIRED_JOB_FIELD_SCHEMA = vol.All(vol.Coerce(int), vol.In([0, 1]))

START_MOW_SCHEMA: dict[str | vol.Marker, Any] = {
    # No defaults: a route field left out keeps the config entity's value.
    vol.Optional("modify"): cv.boolean,
    vol.Optional("is_mow"): cv.boolean,
    vol.Optional("is_dump"): cv.boolean,
    vol.Optional("is_edge"): cv.boolean,
    vol.Optional("collect_grass_frequency"): vol.All(
        vol.Coerce(int), vol.Range(min=5, max=100)
    ),
    vol.Optional("border_mode"): vol.All(vol.Coerce(int), vol.In([0, 1])),
    vol.Optional("job_version"): vol.Coerce(int),
    vol.Optional("job_id"): vol.Coerce(int),
    vol.Optional("speed"): vol.All(vol.Coerce(float), vol.Range(min=0.2, max=1.2)),
    vol.Optional("ultra_wave"): vol.All(vol.Coerce(int), vol.In([0, 1, 2, 10, 11])),
    vol.Optional("channel_mode"): vol.All(vol.Coerce(int), vol.In([0, 1, 2, 3])),
    vol.Optional("channel_width"): vol.All(vol.Coerce(int), vol.Range(min=5, max=35)),
    vol.Optional("blade_height"): vol.All(vol.Coerce(int), vol.Range(min=15, max=100)),
    vol.Optional("toward"): vol.All(vol.Coerce(int), vol.Range(min=-180, max=180)),
    vol.Optional("toward_included_angle"): vol.All(
        vol.Coerce(int), vol.Range(min=-180, max=180)
    ),
    vol.Optional("toward_mode"): vol.All(vol.Coerce(int), vol.In([0, 1, 2])),
    vol.Optional("mowing_laps"): _in_enum(BorderPatrolMode),
    vol.Optional("obstacle_laps"): _in_enum(ObstacleLapsMode),
    vol.Optional("start_progress"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
    vol.Optional("auto_change_direction"): vol.All(vol.Coerce(int), vol.In([0, 1])),
    vol.Optional("ride_boundary_distance"): vol.All(
        vol.Coerce(float), vol.Range(min=0, max=1)
    ),
    vol.Optional("areas"): vol.All(cv.ensure_list, [cv.entity_id]),
    vol.Optional(_RETIRED_JOB_FIELD): _RETIRED_JOB_FIELD_SCHEMA,
}

#: A plan takes the route settings of a new job; it neither modifies nor starts one.
PLAN_ROUTE_SCHEMA: dict[str | vol.Marker, Any] = {
    key: value
    for key, value in START_MOW_SCHEMA.items()
    if key not in ("modify", _RETIRED_JOB_FIELD)
}

#: How long to wait for the mower to report the mode a job transition leads to.
_MODE_WAIT_TIMEOUT = 60

#: Modes that hold no job and no movement: pausing or stopping has nothing left to do.
_RESTING_MODES = (
    WorkMode.MODE_READY,
    WorkMode.MODE_CHARGING,
    WorkMode.MODE_SLEEPING,
)
_PAUSED_MODES = (WorkMode.MODE_PAUSE, WorkMode.MODE_CHARGING_PAUSE)

#: Everything the app's in-job editor can change on a job already running.
#: Deliberately excludes the job's identity and geometry — areas, route angle,
#: route-angle mode and perimeter laps — which ``async_modify_plan_route``
#: forces back from the device so a tweak cannot re-plan the job.
MODIFY_RUNNING_JOB_SCHEMA: dict[str | vol.Marker, Any] = {
    vol.Optional("blade_height"): vol.All(vol.Coerce(int), vol.Range(min=15, max=100)),
    vol.Optional("speed"): vol.All(vol.Coerce(float), vol.Range(min=0.2, max=1.2)),
    vol.Optional("ultra_wave"): vol.All(vol.Coerce(int), vol.In([0, 1, 2, 10, 11, 12])),
    vol.Optional("channel_width"): vol.All(vol.Coerce(int), vol.Range(min=5, max=35)),
    vol.Optional("channel_mode"): vol.All(vol.Coerce(int), vol.In([0, 1, 2, 3])),
    vol.Optional("obstacle_laps"): _in_enum(ObstacleLapsMode),
    vol.Optional("auto_change_direction"): vol.All(vol.Coerce(int), vol.In([0, 1])),
    # The cloud schema caps progress at 99.
    vol.Optional("start_progress"): vol.All(vol.Coerce(int), vol.Range(min=0, max=99)),
    vol.Optional(_RETIRED_JOB_FIELD): _RETIRED_JOB_FIELD_SCHEMA,
}

START_STOP_BLADES_SCHEMA = {
    vol.Required("start_stop", default=True): cv.boolean,
    # Left out, the Blade height entity's value applies.
    vol.Optional("blade_height"): vol.All(vol.Coerce(int), vol.Range(min=15, max=100)),
}

SET_NON_WORK_HOURS_SCHEMA = {
    vol.Required("start_time"): cv.time,
    vol.Required("end_time"): cv.time,
}

SET_BLADE_WARNING_TIME_SCHEMA = {
    vol.Required("hours"): vol.All(vol.Coerce(int), vol.Range(min=1, max=9999)),
}

SET_BLADE_HEIGHT_SCHEMA = {
    vol.Required("height"): vol.All(vol.Coerce(int), vol.Range(min=15, max=100)),
}


def get_entity_attribute(
    hass: HomeAssistant, entity_id: str, attribute_name: str
) -> str | None:
    """Return a named attribute from a HA entity state, or None if unavailable."""
    # Get the state object of the entity
    entity = hass.states.get(entity_id)

    # Check if the entity exists and has attributes
    if entity and attribute_name in entity.attributes:
        # Return the specific attribute
        return cast(str | None, entity.attributes.get(attribute_name))
    # Return None if the entity or attribute does not exist
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MammotionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Mammotion Lawn Mower config entry."""
    mammotion_devices = entry.runtime_data.mowers

    entities = [
        MammotionLawnMowerEntity(mower.reporting_coordinator)
        for mower in mammotion_devices
    ]

    async_add_entities(entities)

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_START_MOWING,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=START_MOW_SCHEMA,
        func="async_start_mowing",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_PLAN_ROUTE,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=PLAN_ROUTE_SCHEMA,
        func="async_plan_route",
        supports_response=SupportsResponse.ONLY,
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_MODIFY_RUNNING_JOB,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=MODIFY_RUNNING_JOB_SCHEMA,
        func="async_modify_running_job",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_CANCEL_JOB,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_stop",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_START_STOP_BLADES,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=START_STOP_BLADES_SCHEMA,
        func="async_start_stop_blades",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_NON_WORK_HOURS,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=SET_NON_WORK_HOURS_SCHEMA,
        func="async_set_non_work_hours",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_RESET_BLADE_TIME,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_reset_blade_time",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_BLADE_WARNING_TIME,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=SET_BLADE_WARNING_TIME_SCHEMA,
        func="async_set_blade_warning_time",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_BLADE_HEIGHT,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=SET_BLADE_HEIGHT_SCHEMA,
        func="async_set_blade_height",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_START_DUMP_POINT_SETUP,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_start_dump_point_setup",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_ADD_DUMP_POINT,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_add_dump_point",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_UNDO_DUMP_POINT,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_undo_dump_point",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_FINISH_DUMP_POINT_SETUP,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_finish_dump_point_setup",
    )
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_FINISH_OUTSIDE_DUMP_POINT,
        entity_domain=LAWN_MOWER_DOMAIN,
        schema=None,
        func="async_finish_outside_dump_point",
    )


class MammotionLawnMowerEntity(MammotionBaseEntity, LawnMowerEntity):  # type: ignore[misc]
    """Representation of a Mammotion Lawn Mower."""

    def __init__(self, coordinator: MammotionReportUpdateCoordinator) -> None:
        """Initialize the Lawn Mower."""
        super().__init__(coordinator, "mower")
        self._attr_name = None  # main feature of device
        features = (
            LawnMowerEntityFeature.DOCK
            | LawnMowerEntityFeature.PAUSE
            | LawnMowerEntityFeature.START_MOWING
        )
        if HAS_STOP_AND_IDLE:
            features |= LawnMowerEntityFeature.STOP
        self._attr_supported_features = features

    @property
    def rpt_dev_status(self) -> DeviceData:
        """Return the device status."""
        return self.coordinator.data.report_data.dev

    @property
    def report_data(self) -> ReportData:
        """Return the report data."""
        return self.coordinator.data.report_data

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the running job, so a card can show and change what is being mown."""
        return {
            "running_job": self.coordinator.running_job,
            "running_job_modifiable": self.coordinator.running_job_modifiable,
        }

    @property
    def activity(self) -> LawnMowerActivity | None:
        """Return the state of the mower."""

        charge_state = self.rpt_dev_status.charge_state
        mode = self.rpt_dev_status.sys_status
        if mode is None:
            return None

        LOGGER.debug("activity mode %s", mode)
        match mode:
            case WorkMode.MODE_PAUSE | WorkMode.MODE_CHARGING_PAUSE:
                return LawnMowerActivity.PAUSED
            case WorkMode.MODE_WORKING | WorkMode.MODE_MANUAL_MOWING:
                return LawnMowerActivity.MOWING
            case WorkMode.MODE_RETURNING:
                return LawnMowerActivity.RETURNING
            case (
                WorkMode.MODE_LOCK
                | WorkMode.MODE_SYSTEM_ERROR
                | WorkMode.MODE_LOCATION_ERROR
                | WorkMode.MODE_OTA_UPGRADE_FAIL
            ):
                return LawnMowerActivity.ERROR
            case WorkMode.MODE_CHARGING:
                return LawnMowerActivity.DOCKED
            # None of these says what the mower is doing, whatever the charge state beside it.
            case (
                WorkMode.MODE_NOT_ACTIVE
                | WorkMode.MODE_ONLINE
                | WorkMode.MODE_OFFLINE
                | WorkMode.MODE_POWER_OFF
                | WorkMode.MODE_DISABLE
                | WorkMode.MODE_UNCONNECTED
            ):
                return None
        if WorkMode(mode) == WorkMode.UNKNOWN:
            return None
        if charge_state != 0:
            return LawnMowerActivity.DOCKED
        # Older Home Assistant has no idle activity; paused is the closest it has.
        return LawnMowerActivity.IDLE if HAS_STOP_AND_IDLE else LawnMowerActivity.PAUSED

    def _drop_retired_job_field(
        self, service_name: str, kwargs: dict[str, Any]
    ) -> None:
        """Ignore a retired field and point the user at the automation still sending it."""
        if kwargs.pop(_RETIRED_JOB_FIELD, None) is None:
            return
        service_id = f"{DOMAIN}.{service_name}"
        LOGGER.warning(
            "%s no longer supports %s; the value is ignored, remove it from the calling automation or script",
            service_id,
            _RETIRED_JOB_FIELD,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"deprecated_{_RETIRED_JOB_FIELD}_{service_name}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=f"deprecated_{_RETIRED_JOB_FIELD}",
            translation_placeholders={
                "service": service_id,
                "field": _RETIRED_JOB_FIELD,
            },
        )

    def _check_auto_laps(self, kwargs: dict[str, Any]) -> None:
        """Refuse Auto perimeter or no-go zone laps the model does not offer."""
        check_auto_laps(
            self.coordinator,
            "mowing_laps",
            kwargs.get("mowing_laps"),
            WorkSettingCode.edge_mode,
        )
        check_auto_laps(
            self.coordinator,
            "obstacle_laps",
            kwargs.get("obstacle_laps"),
            WorkSettingCode.obstacle_edge_mode,
        )

    async def async_start_mowing(self, **kwargs: Any) -> None:
        """Start a job, or resume the paused one when no new route is asked for."""
        await self._async_start_job(plan_only=False, **kwargs)

    async def _async_start_job(self, *, plan_only: bool, **kwargs: Any) -> None:  # noqa: C901
        """Plan the job *kwargs* describe and, unless *plan_only*, start it."""
        trans_key = "pause_failed"
        self._drop_retired_job_field(SERVICE_START_MOWING, kwargs)
        self._check_auto_laps(kwargs)

        await self.coordinator.async_ensure_fresh_state(wait=True)

        modify_plan = kwargs.pop("modify", False)
        areas = [
            # TODO this should not need to be cast.
            int(entity_hash)
            for entity_id in kwargs.pop("areas", [])
            if (entity_hash := get_entity_attribute(self.hass, entity_id, "hash"))
            is not None
        ]
        new_job = bool(kwargs or areas or plan_only)

        # A copy: the route builder writes into the settings it is given.
        operational_settings = copy(self.coordinator.operation_settings)
        if areas:
            operational_settings.areas = list(dict.fromkeys(areas))
        for key, value in kwargs.items():
            setattr(operational_settings, key, value)
        LOGGER.debug(kwargs)
        LOGGER.debug(operational_settings)

        mode = self.rpt_dev_status.sys_status
        breakpoint_reason = self.report_data.work.break_point_reason
        # Checked on the state just refreshed: a job started elsewhere may not have shown yet.
        if plan_only and (
            mode in MOWING_ACTIVE_MODES or breakpoint_reason != BreakPointReason.NONE
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="plan_needs_idle_mower",
                translation_placeholders={"device_name": self.coordinator.device_name},
            )
        if mode is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="device_not_ready"
            )

        # Before anything is sent: cancelling the return first would strand the mower.
        if (
            not new_job
            and not modify_plan
            and mode in (WorkMode.MODE_PAUSE, WorkMode.MODE_RETURNING)
            and breakpoint_reason == BreakPointReason.NONE
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_job_to_resume",
                translation_placeholders={"device_name": self.coordinator.device_name},
            )

        # The app ends a job from a paused return to the dock, but never resumes it there.
        replaces_paused_return = (
            new_job and not modify_plan and mode == WorkMode.MODE_CHARGING_PAUSE
        )
        if replaces_paused_return or mode in (
            WorkMode.MODE_PAUSE,
            WorkMode.MODE_READY,
            WorkMode.MODE_RETURNING,
            WorkMode.MODE_WORKING,
            WorkMode.MODE_INITIALIZATION,
        ):
            try:
                if modify_plan:
                    await self.coordinator.async_modify_plan_route(
                        operational_settings, priority=Priority.USER
                    )
                    return

                if new_job and mode in (
                    *_PAUSED_MODES,
                    WorkMode.MODE_WORKING,
                    WorkMode.MODE_RETURNING,
                ):
                    await self._async_end_job(mode)
                    trans_key = "start_failed"
                    mode = await self._async_wait_for_mode(
                        WorkMode.MODE_READY, failure_key=trans_key
                    )
                    # The breakpoint still reported belongs to the job just ended.
                    breakpoint_reason = BreakPointReason.NONE
                elif (
                    new_job
                    and mode in (WorkMode.MODE_READY, WorkMode.MODE_INITIALIZATION)
                    and breakpoint_reason != BreakPointReason.NONE
                ):
                    # The app refuses to plan a job while a breakpoint stands.
                    await self._async_end_job(WorkMode.MODE_PAUSE)
                    trans_key = "start_failed"
                    mode = await self._async_wait_for_mode(
                        WorkMode.MODE_READY,
                        WorkMode.MODE_INITIALIZATION,
                        failure_key=trans_key,
                        job_ended=True,
                    )
                    breakpoint_reason = BreakPointReason.NONE
                elif mode == WorkMode.MODE_RETURNING:
                    trans_key = "dock_cancel_failed"
                    await self.coordinator.async_send_and_wait(
                        "cancel_return_to_dock",
                        "todev_taskctrl_ack",
                        priority=Priority.USER,
                        failure_key=trans_key,
                    )
                    mode = await self._async_wait_for_mode(
                        WorkMode.MODE_PAUSE, WorkMode.MODE_READY, failure_key=trans_key
                    )
                if mode == WorkMode.MODE_PAUSE:
                    trans_key = "resume_failed"
                    await self.coordinator.async_send_command(
                        "resume_execute_task",
                        priority=Priority.USER,
                        failure_key=trans_key,
                    )
                    await self._async_planning_step(
                        self.coordinator.async_send_and_wait(
                            "query_generate_route_information",
                            "bidire_reqconver_path",
                            priority=Priority.USER,
                            failure_key=trans_key,
                        )
                    )
                    await self._async_wait_for_mode(
                        WorkMode.MODE_WORKING, failure_key=trans_key
                    )
                if mode in (WorkMode.MODE_READY, WorkMode.MODE_INITIALIZATION):
                    trans_key = "start_failed"
                    if breakpoint_reason != BreakPointReason.NONE:
                        await self._async_planning_step(
                            self.coordinator.async_send_and_wait(
                                "query_generate_route_information",
                                "bidire_reqconver_path",
                                priority=Priority.USER,
                                failure_key=trans_key,
                            )
                        )
                        if not plan_only:
                            await self.coordinator.async_send_and_wait(
                                "start_job",
                                "todev_taskctrl_ack",
                                priority=Priority.USER,
                                failure_key=trans_key,
                            )
                        return
                    if await self._async_planning_step(
                        self.coordinator.async_plan_route(
                            operational_settings,
                            priority=Priority.USER,
                            failure_key=trans_key,
                        )
                    ):
                        if not plan_only:
                            await self.coordinator.async_send_and_wait(
                                "start_job",
                                "todev_taskctrl_ack",
                                priority=Priority.USER,
                                failure_key=trans_key,
                            )

            except COMMAND_EXCEPTIONS as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key=trans_key
                ) from exc
            finally:
                await self.coordinator.async_request_report_snapshot()
        else:
            raise self._refused_in(mode)

    def _refused_in(self, mode: int) -> ServiceValidationError:
        """Return the error for an action the mower cannot take in *mode*."""
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="refused_in_mode",
            translation_placeholders={
                "device_name": self.coordinator.device_name,
                "mode": device_mode(mode)
                .removeprefix("MODE_")
                .replace("_", " ")
                .lower(),
            },
        )

    async def async_dock(self) -> None:
        """Send the mower to the dock; nothing to do when it is there or on its way."""
        await self.coordinator.async_ensure_fresh_state(wait=True)
        await self.coordinator.async_start_report_stream()
        mode = self.rpt_dev_status.sys_status
        if mode is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="device_not_ready"
            )
        if self.rpt_dev_status.charge_state != 0 or mode == WorkMode.MODE_RETURNING:
            return
        if mode not in (WorkMode.MODE_WORKING, WorkMode.MODE_READY, *_PAUSED_MODES):
            raise self._refused_in(mode)

        trans_key = "pause_failed"
        try:
            if mode == WorkMode.MODE_WORKING:
                await self.coordinator.async_send_command(
                    "pause_execute_task",
                    priority=Priority.USER,
                    failure_key=trans_key,
                )
            trans_key = "dock_failed"
            await self.coordinator.async_send_command(
                "return_to_dock",
                priority=Priority.USER,
                failure_key=trans_key,
            )
            await self.coordinator.async_wait_for(
                lambda state: (
                    isinstance(state, MowingDevice)
                    and (
                        state.report_data.dev.sys_status == WorkMode.MODE_RETURNING
                        or state.report_data.dev.charge_state != 0
                    )
                ),
                timeout=_MODE_WAIT_TIMEOUT,
                failure_key="command_unconfirmed",
            )
        except COMMAND_EXCEPTIONS as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=trans_key
            ) from exc
        finally:
            await self.coordinator.async_request_report_snapshot()

    async def async_pause(self) -> None:
        """Pause the job or the return to the dock; nothing to do when standing still."""
        await self.coordinator.async_ensure_fresh_state(wait=True)
        mode = self.rpt_dev_status.sys_status
        if mode is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="device_not_ready"
            )
        if mode in (*_RESTING_MODES, *_PAUSED_MODES):
            return
        if mode == WorkMode.MODE_WORKING:
            command, trans_key = "pause_execute_task", "pause_failed"
        elif mode == WorkMode.MODE_RETURNING:
            command, trans_key = "cancel_return_to_dock", "dock_cancel_failed"
        else:
            raise self._refused_in(mode)

        try:
            await self.coordinator.async_send_command(
                command, priority=Priority.USER, failure_key=trans_key
            )
            await self._async_wait_for_mode(
                *_PAUSED_MODES, WorkMode.MODE_READY, failure_key="command_unconfirmed"
            )
        except COMMAND_EXCEPTIONS as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=trans_key
            ) from exc
        finally:
            await self.coordinator.async_request_report_snapshot()

    async def async_stop(self) -> None:
        """Cancel the current job without sending the mower back to the dock."""
        await self.coordinator.async_ensure_fresh_state(wait=True)
        mode = self.rpt_dev_status.sys_status
        if mode is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="device_not_ready"
            )
        if mode in _RESTING_MODES:
            return

        # A paused return to the dock still holds the job; the app ends it from there too.
        if mode not in (
            *_PAUSED_MODES,
            WorkMode.MODE_WORKING,
            WorkMode.MODE_RETURNING,
        ):
            raise self._refused_in(mode)
        try:
            await self._async_end_job(mode)
        finally:
            await self.coordinator.async_request_report_snapshot()

    @staticmethod
    async def _async_planning_step(step: Awaitable[object]) -> object:
        """Await a route planning step, carrying on if only its reply went missing.

        The planning replies often go unmatched (#848) although the mower took the
        command, so start_job still has to follow; every other failure propagates.
        """
        try:
            return await step
        except HomeAssistantError as exc:
            if exc.translation_key != "command_unconfirmed":
                raise
            LOGGER.debug("Route planning reply unconfirmed, continuing: %s", exc)
            return True

    async def _async_end_job(self, mode: int) -> None:
        """Stop the mower moving, then send cancel_job once it reports PAUSE."""
        trans_key = "pause_failed"
        try:
            if mode == WorkMode.MODE_WORKING:
                await self.coordinator.async_send_command(
                    "pause_execute_task", priority=Priority.USER, failure_key=trans_key
                )
                mode = await self._async_wait_for_mode(
                    WorkMode.MODE_PAUSE, failure_key=trans_key
                )
            elif mode == WorkMode.MODE_RETURNING:
                trans_key = "dock_failed"
                await self.coordinator.async_send_command(
                    "cancel_return_to_dock",
                    priority=Priority.USER,
                    failure_key=trans_key,
                )
                mode = await self._async_wait_for_mode(
                    WorkMode.MODE_PAUSE, WorkMode.MODE_READY, failure_key=trans_key
                )

            if mode in _PAUSED_MODES:
                trans_key = "pause_failed"
                await self.coordinator.async_send_command(
                    "cancel_job", priority=Priority.USER, failure_key=trans_key
                )
        except COMMAND_EXCEPTIONS as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key=trans_key
            ) from exc

    async def _async_wait_for_mode(
        self,
        *modes: WorkMode,
        failure_key: str,
        job_ended: bool = False,
    ) -> WorkMode:
        """Return the first of *modes* the mower reports, raising *failure_key* if none comes.

        With *job_ended*, the breakpoint must also have cleared.
        """
        reported = await self.coordinator.async_wait_for(
            lambda state: (
                isinstance(state, MowingDevice)
                and state.report_data.dev.sys_status in modes
                and not (
                    job_ended
                    and state.report_data.work.break_point_reason
                    != BreakPointReason.NONE
                )
            ),
            timeout=_MODE_WAIT_TIMEOUT,
            failure_key=failure_key,
        )
        return WorkMode(reported.report_data.dev.sys_status)

    async def async_plan_route(self, **kwargs: Any) -> ServiceResponse:
        """Plan a route without starting it and return the route the mower planned.

        Refused while the mower holds a job, running or unfinished: planning would end it.
        """
        await self._async_start_job(plan_only=True, **kwargs)
        return await self.coordinator.async_planned_route()

    async def async_modify_running_job(self, **kwargs: Any) -> None:
        """Change settings on the job already running, without re-planning it."""
        self._drop_retired_job_field(SERVICE_MODIFY_RUNNING_JOB, kwargs)
        self._check_auto_laps(kwargs)
        await self.coordinator.async_modify_running_job(
            priority=Priority.USER, **kwargs
        )

    async def async_start_stop_blades(
        self, start_stop: bool, blade_height: int | None = None
    ) -> None:
        """Start or stop the blades, at the Blade height entity's value unless given."""
        await self.coordinator.async_start_stop_blades(
            start_stop=start_stop, blade_height=blade_height
        )

    async def async_set_non_work_hours(self, **kwargs: Any) -> None:
        """Set Non Work Hours."""
        start_time: time = kwargs["start_time"]
        end_time: time = kwargs["end_time"]

        await self.coordinator.async_set_non_work_hours(
            start_time=start_time.strftime("%H:%M"), end_time=end_time.strftime("%H:%M")
        )

    async def async_reset_blade_time(self) -> None:
        """Reset blade used time to zero."""
        if DeviceType.is_luba1(self.coordinator.device_name):
            return
        await self.coordinator.async_reset_blade_time()

    async def async_set_blade_warning_time(self, hours: int) -> None:
        """Set blade replacement warning threshold in hours."""
        if DeviceType.is_luba1(self.coordinator.device_name):
            return
        await self.coordinator.async_set_blade_warning_time(hours=hours)

    async def async_set_blade_height(self, height: int) -> None:
        """Send a blade height directly to the mower's cutter motor."""
        await self.coordinator.async_blade_height(height)

    def _assert_grass_collection(self) -> None:
        """Reject the dump-point services on mowers that take no collector."""
        if not supports_grass_collection(self.coordinator.device_name):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="grass_collection_unsupported",
            )

    async def async_start_dump_point_setup(self) -> None:
        """Put the mower into grass-collection point setup mode."""
        self._assert_grass_collection()
        await self.coordinator.async_enter_dump_point_setup()

    async def async_add_dump_point(self) -> None:
        """Record a grass-collection point at the mower's current position."""
        self._assert_grass_collection()
        await self.coordinator.async_add_dump_point()

    async def async_undo_dump_point(self) -> None:
        """Undo the last recorded grass-collection point."""
        self._assert_grass_collection()
        await self.coordinator.async_revoke_dump_point()

    async def async_finish_dump_point_setup(self) -> None:
        """Save the recorded grass-collection points and leave setup mode."""
        self._assert_grass_collection()
        await self.coordinator.async_exit_dump_point_setup()

    async def async_finish_outside_dump_point(self) -> None:
        """Finish a collection point recorded outside the mowing area."""
        self._assert_grass_collection()
        await self.coordinator.async_finish_outside_dump_point()

    async def async_added_to_hass(self) -> None:
        """Register callbacks and verify device linkage after HA setup."""
        await super().async_added_to_hass()

        # Ensure the entity is actually linked to a device
        if not self.coordinator.device_name:
            return

        device_registry = dr.async_get(self.hass)

        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, self.coordinator.unique_name),
            self.coordinator.config_entry.entry_id,
        )

        if device:
            for conn_type, value in device.connections:
                if conn_type == dr.CONNECTION_NETWORK_MAC:
                    self.coordinator.data.mower_state.wifi_mac = value
                elif conn_type == dr.CONNECTION_BLUETOOTH:
                    self.coordinator.data.mower_state.ble_mac = value
