"""Mammotion services."""

from __future__ import annotations

import dataclasses
from enum import IntEnum
from typing import TYPE_CHECKING, Any, cast

import voluptuous as vol
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util
from pymammotion.data.model.generate_route_information import (
    GenerateRouteInformation,
)
from pymammotion.data.model.hash_list import CommDataCouple, Plan, SvgFrameList
from pymammotion.data.model.mowing_modes import (
    BorderPatrolMode,
    CuttingMode,
    DetectionStrategy,
    MowOrder,
    ObstacleLapsMode,
    PathAngleSetting,
)
from pymammotion.data.model.pool_state import PoolPlan
from pymammotion.http.model.map_backup import BACKUP_STATE_DONE, BackupMapItem
from pymammotion.http.model.product_params import WorkSettingCode
from pymammotion.utility.device_type import DeviceType

from .const import DOMAIN, LOGGER
from .coordinator import (
    MammotionBaseUpdateCoordinator,
    MammotionReportUpdateCoordinator,
    MammotionSpinoCoordinator,
)
from .entity import device_firmware_version

if TYPE_CHECKING:
    from collections.abc import Mapping

    from . import MammotionConfigEntry
from .geojson_utils import apply_geojson_offset
from .models import MammotionMowerData

SERVICE_GET_GEOJSON = "get_geojson"
SERVICE_GET_MOW_PATH_GEOJSON = "get_mow_path_geojson"
SERVICE_GET_MOW_PROGRESS_GEOJSON = "get_mow_progress_geojson"
SERVICE_FETCH_MOW_PATH = "fetch_mow_path"
SERVICE_GET_MAP_DATA = "get_map_data"
SERVICE_SVG_ADD = "svg_add"
SERVICE_SVG_UPDATE = "svg_update"
SERVICE_SVG_DELETE = "svg_delete"

# --- Task / schedule CRUD services ---------------------------------------
# Modify ops target a task button entity (entity_id).  Create / refresh
# target the device's lawn_mower or vacuum entity.  See
# ``docs/tasks_and_schedules.md`` in pymammotion for the wire protocol
# every one of these wraps.
SERVICE_CREATE_TASK = "create_task"
SERVICE_EDIT_TASK = "edit_task"
SERVICE_RENAME_TASK = "rename_task"
SERVICE_SET_TASK_ENABLED = "set_task_enabled"
SERVICE_DELETE_TASK = "delete_task"
SERVICE_COPY_TASK = "copy_task"
SERVICE_REFRESH_TASKS = "refresh_tasks"
# Read the schedules back.  ``refresh_tasks`` re-syncs them from the device;
# this returns what the integration now holds, so a script can confirm a
# ``set_task_enabled`` actually landed (issue #890).
SERVICE_GET_TASKS = "get_tasks"
SERVICE_GET_TASK = "get_task"
# "start task" === "start schedule" — runs a stored mower schedule now.
# Backed by ``NavPlanTaskExecute(sub_cmd=1, id=plan_id)`` on the wire (see
# APK ``MACommandHelper.singleSchedule`` / docs/tasks_and_schedules.md § 1.6).
# Spino has no equivalent in the proto — the service rejects Spino targets
# with a translated error.
SERVICE_START_TASK = "start_task"

# Cloud map backup and restore (``/device-server/v1/map/backup`` in the app).
# Everything but the reads is admin-only: a restore overwrites the mower's map.
SERVICE_BACKUP_MAP = "backup_map"
SERVICE_RESTORE_MAP = "restore_map"
SERVICE_GET_MAP_BACKUPS = "get_map_backups"
SERVICE_GET_MAP_BACKUP_PROGRESS = "get_map_backup_progress"
SERVICE_CANCEL_MAP_BACKUP = "cancel_map_backup"
SERVICE_DELETE_MAP_BACKUP = "delete_map_backup"

# Optional schedule fields shared by both device kinds.  The HA service
# layer normalises them into the per-kind Plan / PoolPlan dataclass.  No
# defaults: an edit must leave whatever the caller omits as stored.
_SCHEDULE_FIELDS = {
    # 1 = Sunday … 7 = Saturday, as the mower stores them; it drops a 0.
    vol.Optional("weeks"): vol.All(
        cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=1, max=7))]
    ),
    vol.Optional("start_time"): cv.string,  # "HH:MM"
    vol.Optional("end_time"): cv.string,
    vol.Optional("start_date"): cv.string,
    vol.Optional("end_date"): cv.string,
    vol.Optional("trigger_type"): vol.All(vol.Coerce(int), vol.Range(min=0, max=3)),
    vol.Optional("day"): vol.All(vol.Coerce(int), vol.Range(min=0)),
    # Mower m/s (float); a Spino takes whole numbers only (_check_spino_speed).
    vol.Optional("speed"): vol.All(vol.Coerce(float), vol.Range(min=0)),
}


def _in_enum(enum: type[IntEnum]) -> vol.All:
    """Accept the values of a pymammotion enum, so the range cannot drift from the library."""
    return vol.All(vol.Coerce(int), vol.In([member.value for member in enum]))


# Mower-only fields keyed by the names used on ``pymammotion.Plan``.
_MOWER_ONLY_FIELDS = {
    vol.Optional("knife_height"): vol.All(vol.Coerce(int), vol.Range(min=20, max=100)),
    vol.Optional("edge_mode"): _in_enum(BorderPatrolMode),
    vol.Optional("border_mode"): _in_enum(MowOrder),
    vol.Optional("obstacle_laps"): _in_enum(ObstacleLapsMode),
    vol.Optional("route_model"): _in_enum(CuttingMode),
    vol.Optional("ultrasonic_barrier"): _in_enum(DetectionStrategy),
    vol.Optional("ride_boundary_distance"): vol.All(
        vol.Coerce(float), vol.Range(min=0, max=1)
    ),
    # None is what get_task reports for a plan the device sent no setting for.
    vol.Optional("auto_change_direction"): vol.Any(
        None, vol.All(vol.Coerce(int), vol.In([0, 1]))
    ),
    vol.Optional("route_angle"): vol.All(vol.Coerce(int), vol.Range(min=0, max=179)),
    vol.Optional("toward_mode"): _in_enum(PathAngleSetting),
    vol.Optional("toward_included_angle"): vol.All(
        vol.Coerce(int), vol.Range(min=-180, max=180)
    ),
    vol.Optional("route_spacing"): vol.All(vol.Coerce(int), vol.Range(min=0)),
    vol.Optional("zone_hashs"): vol.All(cv.ensure_list, [vol.Coerce(int)]),
}

# Spino-only fields keyed by names on ``pymammotion.PoolPlan``.
_SPINO_ONLY_FIELDS = {
    vol.Optional("work_mode"): vol.All(vol.Coerce(int), vol.Range(min=0, max=6)),
    vol.Optional("sub_mode"): vol.All(cv.ensure_list, [vol.Coerce(int)]),
    vol.Optional("operating_power"): vol.All(vol.Coerce(int), vol.Range(min=0)),
    vol.Optional("starttime"): vol.All(vol.Coerce(int), vol.Range(min=0)),
}


def _merge_fields(*field_sets: dict[Any, Any]) -> dict[Any, Any]:
    """Merge service field sets, refusing a field that two of them define.

    A dict merge would let the later set's validator silently replace the
    earlier one's for a shared name.
    """
    merged: dict[Any, Any] = {}
    for fields in field_sets:
        if clash := merged.keys() & fields.keys():
            raise ValueError(f"service field defined twice: {sorted(map(str, clash))}")
        merged.update(fields)
    return merged


_TASK_FIELDS = _merge_fields(_SCHEDULE_FIELDS, _MOWER_ONLY_FIELDS, _SPINO_ONLY_FIELDS)


# Task services declare ``target:`` in services.yaml, so the HA UI delivers
# the selected task button(s) under ``entity_id`` as a list — one element per
# selected entity — even when only one is picked.  Plain ``cv.entity_id``
# rejected that list outright, which is why enable/disable (and every other
# task service) failed when invoked from the UI.
#
# Two flavours of validator handle this:
#   * ``cv.entity_ids`` — used by the bulk operations (enable/disable, delete)
#     where applying the same action to many tasks is meaningful.  Always
#     normalises to a list so the handler can iterate.
#   * ``_single_entity_id`` — used by operations that carry per-task identity
#     (edit/rename/copy/create) or target a single device (refresh/start).
#     Accepts the one-element target list and returns the lone entity_id,
#     rejecting ambiguous multi-entity input.
def _single_entity_id(value: Any) -> str:
    """Validate a single entity_id, tolerating the target list form."""
    ids = cv.entity_ids(value)
    if len(ids) != 1:
        raise vol.Invalid("expected exactly one entity_id")
    return ids[0]


CREATE_TASK_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): _single_entity_id,
        vol.Required("name"): cv.string,
        vol.Optional("enabled", default=True): cv.boolean,
        **_TASK_FIELDS,
    },
    extra=vol.ALLOW_EXTRA,
)

EDIT_TASK_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): _single_entity_id,
        vol.Optional("name"): cv.string,
        vol.Optional("enabled"): cv.boolean,
        **_TASK_FIELDS,
    },
    extra=vol.ALLOW_EXTRA,
)

RENAME_TASK_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): _single_entity_id, vol.Required("name"): cv.string},
    extra=vol.ALLOW_EXTRA,
)

SET_TASK_ENABLED_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): cv.entity_ids, vol.Required("enabled"): cv.boolean},
    extra=vol.ALLOW_EXTRA,
)

DELETE_TASK_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): cv.entity_ids}, extra=vol.ALLOW_EXTRA
)

COPY_TASK_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): _single_entity_id, vol.Optional("name"): cv.string},
    extra=vol.ALLOW_EXTRA,
)

REFRESH_TASKS_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): _single_entity_id}, extra=vol.ALLOW_EXTRA
)

START_TASK_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): _single_entity_id}, extra=vol.ALLOW_EXTRA
)

GET_TASKS_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): _single_entity_id}, extra=vol.ALLOW_EXTRA
)

# One mower, given as a UI target (a list) or a plain entity_id string (YAML, the map card).
MOWER_TARGET_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ENTITY_ID): _single_entity_id}, extra=vol.ALLOW_EXTRA
)

GET_TASK_SCHEMA = MOWER_TARGET_SCHEMA.extend({vol.Required("task_id"): cv.string})

BACKUP_MAP_SCHEMA = MOWER_TARGET_SCHEMA.extend(
    {
        vol.Required("name"): vol.All(cv.string, vol.Length(min=1, max=64)),
        vol.Optional("backup_id"): cv.string,
    }
)

MAP_BACKUP_ID_SCHEMA = MOWER_TARGET_SCHEMA.extend(
    {vol.Required("backup_id"): cv.string}
)

MAP_BACKUP_JOB_SCHEMA = MAP_BACKUP_ID_SCHEMA.extend(
    {vol.Optional("restore", default=False): cv.boolean}
)

#: svg_update fields an omitted value takes from the stored tile.
_SVG_TILE_FIELDS = (
    "svg_file_name",
    "scale",
    "rotate",
    "base_width_m",
    "base_height_m",
    "x_move",
    "y_move",
)

SVG_ADD_SCHEMA = MOWER_TARGET_SCHEMA.extend(
    {
        vol.Required("area_hash"): vol.Coerce(int),
        vol.Required("svg_data"): str,
        vol.Optional("svg_file_name", default="pattern.svg"): str,
        vol.Optional("scale", default=1.0): vol.Coerce(float),
        vol.Optional("rotate", default=0.0): vol.Coerce(float),
        vol.Optional("base_width_m", default=2.5): vol.Coerce(float),
        vol.Optional("base_height_m", default=2.5): vol.Coerce(float),
        vol.Optional("x_move"): vol.Coerce(float),
        vol.Optional("y_move"): vol.Coerce(float),
    },
)

SVG_UPDATE_SCHEMA = MOWER_TARGET_SCHEMA.extend(
    {
        vol.Required("device_hash"): vol.Coerce(int),
        vol.Required("area_hash"): vol.Coerce(int),
        vol.Required("svg_data"): str,
        vol.Optional("svg_file_name"): str,
        vol.Optional("scale"): vol.Coerce(float),
        vol.Optional("rotate"): vol.Coerce(float),
        vol.Optional("base_width_m"): vol.Coerce(float),
        vol.Optional("base_height_m"): vol.Coerce(float),
        vol.Optional("x_move"): vol.Coerce(float),
        vol.Optional("y_move"): vol.Coerce(float),
    },
)

SVG_DELETE_SCHEMA = MOWER_TARGET_SCHEMA.extend(
    {
        vol.Required("device_hash"): vol.Coerce(int),
        vol.Required("area_hash"): vol.Coerce(int),
    },
)


_JS_MAX_SAFE_INT = (1 << 53) - 1


def _stringify_large_ints(obj: Any) -> Any:
    """Recursively convert integers beyond JS Number.MAX_SAFE_INTEGER to strings.

    JavaScript's JSON.parse silently loses precision on integers > 2**53-1.
    Converting them to strings before sending over the WebSocket preserves the
    full hash value; Python's vol.Coerce(int) can convert them back on ingress.
    """
    if isinstance(obj, dict):
        return {k: _stringify_large_ints(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_stringify_large_ints(v) for v in obj]
    if (
        isinstance(obj, int)
        and not isinstance(obj, bool)
        and abs(obj) > _JS_MAX_SAFE_INT
    ):
        return str(obj)
    return obj


def _stored_svg_fields(tile: SvgFrameList | None) -> dict[str, Any]:
    """Return the transform a stored SVG tile holds, keyed by svg_update's field names."""
    if tile is None or not tile.data:
        return {}
    stored = tile.data[0].svg_message
    fields = {key: getattr(stored, key) for key in _SVG_TILE_FIELDS}
    if not stored.svg_file_name:
        del fields["svg_file_name"]
    return fields


def _get_mower_by_entity_id(
    hass: HomeAssistant, entity_id: str
) -> MammotionMowerData | None:
    """Find the MammotionMowerData for the given entity_id across all config entries."""

    entity_reg = er.async_get(hass)
    entity_entry = entity_reg.async_get(entity_id)
    if entity_entry is None:
        LOGGER.error("Could not find entity %s", entity_id)
        return None

    entries: list[MammotionConfigEntry] = hass.config_entries.async_entries(DOMAIN)
    for entry in entries:
        if not entry.runtime_data:
            continue
        mower = next(
            (
                m
                for m in entry.runtime_data.mowers
                if entity_entry.unique_id.startswith(
                    m.reporting_coordinator.unique_name
                )
            ),
            None,
        )
        if mower is not None:
            return mower
    return None


def _resolve_mower_task(
    hass: HomeAssistant, entity_id: str
) -> tuple[MammotionReportUpdateCoordinator, str] | None:
    """Resolve a task button entity_id to (coordinator, plan_id) for a mower.

    Returns ``None`` when the entity_id doesn't belong to any mower
    coordinator, or when the suffix isn't a known plan in
    ``coordinator.data.map.plan``.
    """
    entity_reg = er.async_get(hass)
    entry = entity_reg.async_get(entity_id)
    if entry is None:
        return None

    for cfg in hass.config_entries.async_entries(DOMAIN):
        if not cfg.runtime_data:
            continue
        for mower in cfg.runtime_data.mowers:
            prefix = mower.reporting_coordinator.unique_name + "_"
            if not entry.unique_id.startswith(prefix):
                continue
            plan_id = entry.unique_id[len(prefix) :]
            if plan_id in mower.reporting_coordinator.data.map.plan:
                return mower.reporting_coordinator, plan_id
    return None


def _resolve_spino_task(
    hass: HomeAssistant, entity_id: str
) -> tuple[MammotionSpinoCoordinator, int] | None:
    """Resolve a task button entity_id to (coordinator, jobid) for a Spino.

    Returns ``None`` when the entity_id doesn't belong to any Spino
    coordinator, or when the suffix isn't a known jobid in
    ``coordinator.data.plans``.
    """
    entity_reg = er.async_get(hass)
    entry = entity_reg.async_get(entity_id)
    if entry is None:
        return None

    for cfg in hass.config_entries.async_entries(DOMAIN):
        if not cfg.runtime_data:
            continue
        for spino in cfg.runtime_data.spino:
            prefix = spino.coordinator.unique_name + "_"
            if not entry.unique_id.startswith(prefix):
                continue
            suffix = entry.unique_id[len(prefix) :]
            try:
                jobid = int(suffix)
            except ValueError:
                continue
            if jobid in spino.coordinator.data.plans:
                return spino.coordinator, jobid
    return None


def _resolve_device(
    hass: HomeAssistant, entity_id: str
) -> tuple[MammotionReportUpdateCoordinator | MammotionSpinoCoordinator, str] | None:
    """Resolve any entity_id to (coordinator, kind) — used by create / refresh.

    ``kind`` is ``"mower"`` or ``"spino"``.  Returns the *device's* primary
    coordinator regardless of which of the device's entities was targeted.
    """
    entity_reg = er.async_get(hass)
    entry = entity_reg.async_get(entity_id)
    if entry is None:
        return None

    for cfg in hass.config_entries.async_entries(DOMAIN):
        if not cfg.runtime_data:
            continue
        for mower in cfg.runtime_data.mowers:
            if entry.unique_id.startswith(mower.reporting_coordinator.unique_name):
                return mower.reporting_coordinator, "mower"
        for spino in cfg.runtime_data.spino:
            if entry.unique_id.startswith(spino.coordinator.unique_name):
                return spino.coordinator, "spino"
    return None


def _map_backup_info(backup: BackupMapItem) -> dict[str, Any]:
    """Return the service-response view of a stored map backup."""
    return {
        "backup_id": backup.biz_id,
        "name": backup.name,
        "device_name": backup.device_name,
        "nick_name": backup.nick_name,
        "area": backup.area,
        "backup_time": (
            dt_util.utc_from_timestamp(backup.backup_time / 1000).isoformat()
            if backup.backup_time
            else None
        ),
        "state": backup.state,
        "progress": backup.progress,
    }


def _mower_coordinator(
    hass: HomeAssistant, entity_id: str
) -> MammotionReportUpdateCoordinator:
    """Return the reporting coordinator of the mower a service targets."""
    mower = _get_mower_by_entity_id(hass, entity_id)
    if mower is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="mower_not_found",
            translation_placeholders={"entity_id": entity_id},
        )
    return mower.reporting_coordinator


def _task_button_entity_id(
    hass: HomeAssistant,
    coordinator: MammotionReportUpdateCoordinator | MammotionSpinoCoordinator,
    task_id: str,
) -> str | None:
    """Return the entity_id of a task's button, the target edit_task takes."""
    return er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, f"{coordinator.unique_name}_{task_id}"
    )


def _mower_task_info(
    hass: HomeAssistant, coordinator: MammotionReportUpdateCoordinator, plan: Plan
) -> dict[str, Any]:
    """Describe a mower schedule for the get_task / get_tasks responses.

    ``task_id`` matches the task button's attribute of the same name, and the
    settings use edit_task's field names, so a row can be fed back into it.
    """
    running = coordinator.running_plan
    path_order = GenerateRouteInformation.decode_path_order(plan.reserved)
    return {
        "task_id": plan.plan_id,
        "entity_id": _task_button_entity_id(hass, coordinator, plan.plan_id),
        "name": plan.task_name,
        "enabled": plan.is_enabled(),
        "running": running is not None and running.plan_id == plan.plan_id,
        "start_time": plan.start_time,
        "end_time": plan.end_time,
        "weeks": list(plan.weeks),
        "start_date": plan.start_date,
        "end_date": plan.end_date,
        "trigger_type": plan.trigger_type,
        "day": plan.day,
        "knife_height": plan.knife_height,
        "speed": plan.speed,
        "edge_mode": plan.edge_mode,
        "border_mode": path_order.edge_mode,
        "obstacle_laps": path_order.obstacle_laps,
        "route_model": plan.route_model,
        "ultrasonic_barrier": plan.ultrasonic_barrier,
        "ride_boundary_distance": plan.ride_boundary_distance,
        "auto_change_direction": plan.auto_change_direction,
        "route_angle": plan.route_angle,
        "toward_mode": plan.toward_mode,
        "toward_included_angle": plan.toward_included_angle,
        "route_spacing": plan.route_spacing,
        "zone_hashs": list(plan.zone_hashs),
    }


def _spino_task_info(
    hass: HomeAssistant, coordinator: MammotionSpinoCoordinator, plan: PoolPlan
) -> dict[str, Any]:
    """Describe a Spino schedule for the get_tasks response.

    ``start_time`` predates the edit_task-compatible ``starttime`` and is kept
    for existing scripts.
    """
    return {
        "task_id": str(plan.jobid),
        "entity_id": _task_button_entity_id(hass, coordinator, str(plan.jobid)),
        "name": plan.jobname,
        "enabled": plan.enabled,
        "start_time": plan.starttime,
        "starttime": plan.starttime,
        "weeks": list(plan.weeks),
        "start_date": plan.startdate,
        "end_date": plan.enddate,
        "trigger_type": plan.triggertype,
        "day": plan.day,
        "work_mode": plan.work_mode,
        "sub_mode": list(plan.sub_mode),
        "speed": plan.speed,
        "operating_power": plan.operating_power,
    }


def _raise_task_not_found(entity_id: str) -> None:
    """Raise a translated HomeAssistantError when no task matches."""
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="task_not_found",
        translation_placeholders={"plan_id": entity_id},
    )


def _build_mower_plan(data: dict[str, Any], base: Plan | None = None) -> Plan:
    """Map service kwargs onto a ``Plan`` dataclass (mower side).

    When ``base`` is given the unspecified fields come from it (edit
    path); otherwise defaults from ``Plan()`` apply (create path).
    """
    plan = dataclasses.replace(base) if base is not None else Plan()
    if name := data.get("name"):
        plan = plan.with_renamed(name)
    if "enabled" in data:
        plan = plan.with_enabled(bool(data["enabled"]))
    for key in (
        "weeks",
        "start_time",
        "end_time",
        "start_date",
        "end_date",
        "trigger_type",
        "day",
        "knife_height",
        "speed",
        "edge_mode",
        "route_model",
        "ultrasonic_barrier",
        "ride_boundary_distance",
        "route_angle",
        "toward_mode",
        "toward_included_angle",
        "route_spacing",
        "zone_hashs",
    ):
        if key in data:
            plan = dataclasses.replace(plan, **{key: data[key]})
    if (auto_change := data.get("auto_change_direction")) is not None:
        plan = dataclasses.replace(plan, auto_change_direction=bool(auto_change))
    if "border_mode" in data or "obstacle_laps" in data:
        plan = plan.with_path_order(
            border_mode=data.get("border_mode"),
            obstacle_laps=data.get("obstacle_laps"),
        )
    return plan


def _check_auto_change_direction(
    coordinator: MammotionReportUpdateCoordinator, data: Mapping[str, Any]
) -> None:
    """Refuse to switch auto-reverse on where the mower does not offer it.

    pymammotion sends a schedule's setting with no model gate.
    """
    if not data.get("auto_change_direction"):
        return
    if not DeviceType.supports_auto_change_direction(
        coordinator.device_name,
        device_firmware_version(coordinator.data),
        coordinator.device.product_key,
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="auto_change_direction_unsupported",
            translation_placeholders={"device_name": coordinator.device_name},
        )


def check_auto_laps(
    coordinator: MammotionBaseUpdateCoordinator[Any],
    field: str,
    value: int | None,
    code: WorkSettingCode,
) -> None:
    """Refuse Auto laps for *field* where the model's schema does not offer them."""
    if value == BorderPatrolMode.auto and not coordinator.offers_auto_laps(code):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="auto_laps_unsupported",
            translation_placeholders={
                "device_name": coordinator.device_name,
                "field": field,
            },
        )


def _check_auto_edge_laps(
    coordinator: MammotionReportUpdateCoordinator,
    data: Mapping[str, Any],
    stored: Plan | None = None,
) -> None:
    """Refuse Auto perimeter laps the model does not offer; the schedule's own value is let through."""
    if stored is not None and data.get("edge_mode") == stored.edge_mode:
        return
    check_auto_laps(
        coordinator, "edge_mode", data.get("edge_mode"), WorkSettingCode.edge_mode
    )


def _check_auto_obstacle_laps(
    coordinator: MammotionReportUpdateCoordinator,
    data: Mapping[str, Any],
    stored: Plan | None = None,
) -> None:
    """Refuse Auto no-go laps the model does not offer; the schedule's own value is let through."""
    if stored is not None:
        path_order = GenerateRouteInformation.decode_path_order(stored.reserved)
        if data.get("obstacle_laps") == path_order.obstacle_laps:
            return
    check_auto_laps(
        coordinator,
        "obstacle_laps",
        data.get("obstacle_laps"),
        WorkSettingCode.obstacle_edge_mode,
    )


def _check_detection_strategy(
    coordinator: MammotionReportUpdateCoordinator,
    data: Mapping[str, Any],
    stored: Plan | None = None,
) -> None:
    """Refuse an obstacle detection mode the mower's model and firmware do not offer.

    The value the schedule already holds is let through, so a get_task row can
    be fed back unchanged.
    """
    if (value := data.get("ultrasonic_barrier")) is None or (
        stored is not None and value == stored.ultrasonic_barrier
    ):
        return
    offered = DetectionStrategy.for_device(
        coordinator.device_name, device_firmware_version(coordinator.data)
    )
    if value not in offered:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="detection_strategy_unsupported",
            translation_placeholders={
                "device_name": coordinator.device_name,
                "value": str(value),
                "offered": ", ".join(str(int(option)) for option in offered),
            },
        )


def _check_spino_speed(data: Mapping[str, Any]) -> None:
    """Refuse a fractional speed for a Spino, which stores a whole number."""
    if "speed" in data and not float(data["speed"]).is_integer():
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="spino_speed_not_whole",
            translation_placeholders={"speed": str(data["speed"])},
        )


def _build_spino_plan(data: dict[str, Any], base: PoolPlan | None = None) -> PoolPlan:
    """Map service kwargs onto a ``PoolPlan`` dataclass (spino side)."""
    plan = dataclasses.replace(base) if base is not None else PoolPlan()
    if name := data.get("name"):
        plan = plan.with_renamed(name)
    if "enabled" in data:
        plan = plan.with_enabled(bool(data["enabled"]))
    if "weeks" in data:
        plan = dataclasses.replace(plan, weeks=list(data["weeks"]))
    if "sub_mode" in data:
        plan = dataclasses.replace(plan, sub_mode=list(data["sub_mode"]))
    for key, target in (
        ("trigger_type", "triggertype"),
        ("start_date", "startdate"),
        ("end_date", "enddate"),
    ):
        if key in data:
            plan = dataclasses.replace(plan, **{target: data[key]})
    for key in ("day", "work_mode", "operating_power", "starttime"):
        if key in data:
            plan = dataclasses.replace(plan, **{key: data[key]})
    if "speed" in data:
        plan = dataclasses.replace(plan, speed=int(data["speed"]))
    return plan


@callback
def async_setup_services(hass: HomeAssistant) -> None:  # noqa: C901
    """Register Mammotion services."""

    async def handle_get_geojson(call: ServiceCall) -> dict[str, Any]:
        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        if coordinator.is_online():
            await coordinator.async_start_report_stream(duration_ms=300_000)
        return apply_geojson_offset(
            coordinator.data.map.generated_geojson,
            coordinator.map_offset_lat,
            coordinator.map_offset_lon,
        )

    async def handle_get_mow_path_geojson(call: ServiceCall) -> dict[str, Any]:
        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        return apply_geojson_offset(
            coordinator.data.map.generated_mow_path_geojson,
            coordinator.map_offset_lat,
            coordinator.map_offset_lon,
        )

    async def handle_get_mow_progress_geojson(call: ServiceCall) -> dict[str, Any]:
        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        if coordinator.supports_dynamics_line:
            geojson = coordinator.data.map.generated_dynamics_line_geojson
        else:
            geojson = coordinator.data.map.generated_mow_progress_geojson
        coordinator.async_request_mow_progress()
        return apply_geojson_offset(
            geojson, coordinator.map_offset_lat, coordinator.map_offset_lon
        )

    async def handle_fetch_mow_path(call: ServiceCall) -> dict[str, Any]:
        """Fetch the running job's cover path unless a complete one is cached."""
        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        return {"fetch_started": await coordinator.async_check_and_get_mow_path()}

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_GEOJSON,
        handle_get_geojson,
        schema=MOWER_TARGET_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_MOW_PATH_GEOJSON,
        handle_get_mow_path_geojson,
        schema=MOWER_TARGET_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_MOW_PROGRESS_GEOJSON,
        handle_get_mow_progress_geojson,
        schema=MOWER_TARGET_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_FETCH_MOW_PATH,
        handle_fetch_mow_path,
        schema=MOWER_TARGET_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def handle_get_map_data(call: ServiceCall) -> dict[str, Any]:
        device_data = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID]).data
        map_dict = dataclasses.asdict(device_data.map)
        return cast(
            dict[str, Any],
            _stringify_large_ints(
                {
                    "area": map_dict.get("area", {}),
                    "svg": map_dict.get("svg", {}),
                    "area_name": map_dict.get("area_name", []),
                }
            ),
        )

    async def handle_svg_add(call: ServiceCall) -> dict[str, Any]:
        from pymammotion.utility.svg import build_svg_for_area  # noqa: PLC0415

        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        device_data = coordinator.data
        area_hash: int = call.data["area_hash"]
        frame_list = device_data.map.area.get(area_hash)
        boundary: list[CommDataCouple] = []
        if frame_list:
            for frame in sorted(
                frame_list.data, key=lambda f: getattr(f, "current_frame", 0)
            ):
                boundary.extend(getattr(frame, "data_couple", []))
        msg = build_svg_for_area(
            area_hash=area_hash,
            boundary=boundary,
            svg_file_data=call.data["svg_data"],
            svg_file_name=call.data["svg_file_name"],
            scale=call.data["scale"],
            rotate=call.data["rotate"],
            base_width_m=call.data["base_width_m"],
            base_height_m=call.data["base_height_m"],
        )
        if "x_move" in call.data:
            msg.svg_message.x_move = call.data["x_move"]
        if "y_move" in call.data:
            msg.svg_message.y_move = call.data["y_move"]
        result = await coordinator.send_svg_command(msg)
        return {"device_hash": str(result)}

    async def handle_svg_update(call: ServiceCall) -> dict[str, Any]:
        from pymammotion.utility.svg import build_svg_update  # noqa: PLC0415

        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        device_data = coordinator.data
        area_hash: int = call.data["area_hash"]
        frame_list = device_data.map.area.get(area_hash)
        boundary: list[CommDataCouple] = []
        if frame_list:
            for frame in sorted(
                frame_list.data, key=lambda f: getattr(f, "current_frame", 0)
            ):
                boundary.extend(getattr(frame, "data_couple", []))
        fields = _stored_svg_fields(device_data.map.svg.get(call.data["device_hash"]))
        fields.update(
            {key: call.data[key] for key in _SVG_TILE_FIELDS if key in call.data}
        )
        x_move = fields.pop("x_move", None)
        y_move = fields.pop("y_move", None)
        msg = build_svg_update(
            device_hash=call.data["device_hash"],
            area_hash=area_hash,
            boundary=boundary,
            svg_file_data=call.data["svg_data"],
            **fields,
        )
        if x_move is not None:
            msg.svg_message.x_move = x_move
        if y_move is not None:
            msg.svg_message.y_move = y_move
        result = await coordinator.send_svg_command(msg)
        return {"device_hash": str(result)}

    async def handle_svg_delete(call: ServiceCall) -> dict[str, Any]:
        from pymammotion.utility.svg import build_svg_delete  # noqa: PLC0415

        coordinator = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        msg = build_svg_delete(
            device_hash=call.data["device_hash"],
            area_hash=call.data["area_hash"],
        )
        await coordinator.send_svg_command(msg)
        return {}

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_MAP_DATA,
        handle_get_map_data,
        schema=MOWER_TARGET_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SVG_ADD,
        handle_svg_add,
        schema=SVG_ADD_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SVG_UPDATE,
        handle_svg_update,
        schema=SVG_UPDATE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SVG_DELETE,
        handle_svg_delete,
        schema=SVG_DELETE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    # === Task / schedule services =====================================
    #
    # Modify ops (rename / enable / delete / copy / edit) target a task
    # button entity_id; we resolve to the mower or Spino path by checking
    # the entity's owning coordinator.  Create / refresh target *any*
    # entity that belongs to the device (typically the lawn_mower or
    # vacuum entity).

    async def handle_rename_task(call: ServiceCall) -> None:
        entity_id = call.data[ATTR_ENTITY_ID]
        if (mower := _resolve_mower_task(hass, entity_id)) is not None:
            await mower[0].async_rename_mower_task(mower[1], call.data["name"])
            return
        if (spino := _resolve_spino_task(hass, entity_id)) is not None:
            await spino[0].async_rename_spino_task(spino[1], call.data["name"])
            return
        _raise_task_not_found(entity_id)

    async def handle_set_task_enabled(call: ServiceCall) -> None:
        enabled = bool(call.data["enabled"])
        for entity_id in call.data[ATTR_ENTITY_ID]:
            if (mower := _resolve_mower_task(hass, entity_id)) is not None:
                await mower[0].async_set_mower_task_enabled(mower[1], enabled)
                continue
            if (spino := _resolve_spino_task(hass, entity_id)) is not None:
                await spino[0].async_set_spino_task_enabled(spino[1], enabled)
                continue
            _raise_task_not_found(entity_id)

    async def handle_delete_task(call: ServiceCall) -> None:
        for entity_id in call.data[ATTR_ENTITY_ID]:
            if (mower := _resolve_mower_task(hass, entity_id)) is not None:
                await mower[0].async_delete_mower_task(mower[1])
                continue
            if (spino := _resolve_spino_task(hass, entity_id)) is not None:
                await spino[0].async_delete_spino_task(spino[1])
                continue
            _raise_task_not_found(entity_id)

    async def handle_copy_task(call: ServiceCall) -> None:
        entity_id = call.data[ATTR_ENTITY_ID]
        new_name: str | None = call.data.get("name")
        if (mower := _resolve_mower_task(hass, entity_id)) is not None:
            await mower[0].async_copy_mower_task(mower[1], new_name=new_name)
            return
        if (spino := _resolve_spino_task(hass, entity_id)) is not None:
            await spino[0].async_copy_spino_task(spino[1], new_name=new_name)
            return
        _raise_task_not_found(entity_id)

    async def handle_edit_task(call: ServiceCall) -> None:
        entity_id = call.data[ATTR_ENTITY_ID]
        if (mower := _resolve_mower_task(hass, entity_id)) is not None:
            base = mower[0].data.map.plan[mower[1]]
            _check_auto_change_direction(mower[0], call.data)
            _check_detection_strategy(mower[0], call.data, base)
            _check_auto_edge_laps(mower[0], call.data, base)
            _check_auto_obstacle_laps(mower[0], call.data, base)
            await mower[0].async_edit_mower_task(
                _build_mower_plan(dict(call.data), base)
            )
            return
        if (spino := _resolve_spino_task(hass, entity_id)) is not None:
            _check_spino_speed(call.data)
            base = spino[0].data.plans[spino[1]]
            await spino[0].async_edit_spino_task(
                _build_spino_plan(dict(call.data), base)
            )
            return
        _raise_task_not_found(entity_id)

    async def handle_create_task(call: ServiceCall) -> None:
        entity_id = call.data[ATTR_ENTITY_ID]
        resolved = _resolve_device(hass, entity_id)
        if resolved is None:
            _raise_task_not_found(entity_id)
            return  # pragma: no cover — unreachable after raise above
        coord, kind = resolved
        if kind == "mower":
            mower = cast(MammotionReportUpdateCoordinator, coord)
            _check_auto_change_direction(mower, call.data)
            _check_detection_strategy(mower, call.data)
            _check_auto_edge_laps(mower, call.data)
            _check_auto_obstacle_laps(mower, call.data)
            await mower.async_create_mower_task(_build_mower_plan(dict(call.data)))
        else:
            _check_spino_speed(call.data)
            await cast(MammotionSpinoCoordinator, coord).async_create_spino_task(
                _build_spino_plan(dict(call.data))
            )

    async def handle_refresh_tasks(call: ServiceCall) -> None:
        entity_id = call.data[ATTR_ENTITY_ID]
        resolved = _resolve_device(hass, entity_id)
        if resolved is None:
            _raise_task_not_found(entity_id)
            return
        coord, kind = resolved
        if kind == "mower":
            await cast(
                MammotionReportUpdateCoordinator, coord
            ).async_refresh_mower_tasks()
        else:
            await cast(MammotionSpinoCoordinator, coord).async_refresh_spino_tasks()

    async def handle_get_tasks(call: ServiceCall) -> dict[str, Any]:
        """Return the schedules the integration currently holds for a device."""
        entity_id = call.data[ATTR_ENTITY_ID]
        resolved = _resolve_device(hass, entity_id)
        if resolved is None:
            _raise_task_not_found(entity_id)
            return {}
        coord, kind = resolved
        if kind == "mower":
            mower = cast(MammotionReportUpdateCoordinator, coord)
            tasks = [
                _mower_task_info(hass, mower, plan)
                for plan in mower.data.map.plan.values()
            ]
        else:
            spino = cast(MammotionSpinoCoordinator, coord)
            tasks = [
                _spino_task_info(hass, spino, plan)
                for plan in spino.data.plans.values()
            ]
        return cast(dict[str, Any], _stringify_large_ints({"tasks": tasks}))

    async def handle_get_task(call: ServiceCall) -> dict[str, Any]:
        """Return one of a mower's schedules, in the shape edit_task accepts."""
        entity_id = call.data[ATTR_ENTITY_ID]
        task_id = call.data["task_id"]
        coordinator = _mower_coordinator(hass, entity_id)
        if (plan := coordinator.data.map.plan.get(task_id)) is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="task_id_not_found",
                translation_placeholders={"task_id": task_id, "entity_id": entity_id},
            )
        return cast(
            dict[str, Any],
            _stringify_large_ints(_mower_task_info(hass, coordinator, plan)),
        )

    async def handle_start_task(call: ServiceCall) -> None:
        """Run a stored mower schedule immediately ("start task" / "start schedule").

        Backed by the APK's ``singleSchedule(planId)`` →
        ``NavPlanTaskExecute(sub_cmd=1, id=plan_id)`` (file MACommandHelper.java,
        line 1673). Spino has no equivalent in the wire protocol — we raise a
        translated error rather than silently doing nothing so users see why
        the press / service call didn't take effect.
        """
        entity_id = call.data[ATTR_ENTITY_ID]
        if (mower := _resolve_mower_task(hass, entity_id)) is not None:
            await mower[0].start_task(mower[1])
            return
        if _resolve_spino_task(hass, entity_id) is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="start_task_unsupported_on_spino",
            )
        _raise_task_not_found(entity_id)

    for service, handler, schema in (
        (SERVICE_RENAME_TASK, handle_rename_task, RENAME_TASK_SCHEMA),
        (SERVICE_SET_TASK_ENABLED, handle_set_task_enabled, SET_TASK_ENABLED_SCHEMA),
        (SERVICE_DELETE_TASK, handle_delete_task, DELETE_TASK_SCHEMA),
        (SERVICE_COPY_TASK, handle_copy_task, COPY_TASK_SCHEMA),
        (SERVICE_EDIT_TASK, handle_edit_task, EDIT_TASK_SCHEMA),
        (SERVICE_CREATE_TASK, handle_create_task, CREATE_TASK_SCHEMA),
    ):
        async_register_admin_service(hass, DOMAIN, service, handler, schema=schema)
    hass.services.async_register(
        DOMAIN, SERVICE_REFRESH_TASKS, handle_refresh_tasks, schema=REFRESH_TASKS_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_START_TASK, handle_start_task, schema=START_TASK_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_TASKS,
        handle_get_tasks,
        schema=GET_TASKS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_TASK,
        handle_get_task,
        schema=GET_TASK_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    async def handle_backup_map(call: ServiceCall) -> dict[str, Any]:
        """Upload the mower's map to the cloud, as a new backup or over an old one."""
        coord = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        backup = await coord.async_backup_map(
            call.data["name"], call.data.get("backup_id")
        )
        return {"backup_id": backup.biz_id}

    async def handle_restore_map(call: ServiceCall) -> None:
        """Replace the mower's map with a stored backup."""
        coord = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        await coord.async_restore_map(call.data["backup_id"])

    async def handle_get_map_backups(call: ServiceCall) -> dict[str, Any]:
        """Return every map backup on the targeted mower's account."""
        coord = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        backups = await coord.async_list_map_backups()
        return {"backups": [_map_backup_info(backup) for backup in backups]}

    async def handle_get_map_backup_progress(call: ServiceCall) -> dict[str, Any]:
        """Return how far a backup or restore job has got."""
        coord = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        progress = await coord.async_get_map_backup_progress(
            call.data["backup_id"], call.data["restore"]
        )
        return {
            "progress": progress.progress,
            "state": progress.state,
            "finished": progress.state == BACKUP_STATE_DONE,
        }

    async def handle_cancel_map_backup(call: ServiceCall) -> None:
        """Cancel a running backup or restore job."""
        coord = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        await coord.async_cancel_map_backup(
            call.data["backup_id"], call.data["restore"]
        )

    async def handle_delete_map_backup(call: ServiceCall) -> None:
        """Delete a stored map backup."""
        coord = _mower_coordinator(hass, call.data[ATTR_ENTITY_ID])
        await coord.async_delete_map_backup(call.data["backup_id"])

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_BACKUP_MAP,
        handle_backup_map,
        schema=BACKUP_MAP_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_RESTORE_MAP,
        handle_restore_map,
        schema=MAP_BACKUP_ID_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CANCEL_MAP_BACKUP,
        handle_cancel_map_backup,
        schema=MAP_BACKUP_JOB_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DELETE_MAP_BACKUP,
        handle_delete_map_backup,
        schema=MAP_BACKUP_ID_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_MAP_BACKUPS,
        handle_get_map_backups,
        schema=MOWER_TARGET_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_MAP_BACKUP_PROGRESS,
        handle_get_map_backup_progress,
        schema=MAP_BACKUP_JOB_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
