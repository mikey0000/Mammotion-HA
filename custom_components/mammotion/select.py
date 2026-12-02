"""Select entities for the Mammotion integration."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from pymammotion.data.model.device import PoolCleanerDevice
from pymammotion.data.model.device_info import RainProtectionSettings
from pymammotion.data.model.mowing_modes import (
    RAIN_PROTECTION_DELAY_HOURS,
    BorderPatrolMode,
    CuttingMode,
    CuttingSpeedMode,
    DetectionStrategy,
    MowOrder,
    ObstacleLapsMode,
    PathAngleSetting,
    RainProtectionMode,
    TraversalMode,
    TurningMode,
    WildlifeSafety,
)
from pymammotion.data.model.pool_state import (
    PoolBottomType,
    SpinoWorkMode,
    WallMaterial,
)
from pymammotion.http.model.product_params import WorkSettingCode
from pymammotion.messaging.command_queue import Priority
from pymammotion.utility.device_type import DeviceType

from . import MammotionConfigEntry, MammotionReportUpdateCoordinator
from .coordinator import MammotionBaseUpdateCoordinator, MammotionSpinoCoordinator
from .entity import (
    MammotionBaseEntity,
    MammotionBaseSpinoEntity,
    async_add_when_supported,
)


@dataclass(frozen=True, kw_only=True)
class MammotionConfigSelectEntityDescription(SelectEntityDescription):
    """Describes Mammotion select entity."""

    key: str
    options: list[str]
    set_fn: Callable[[MammotionBaseUpdateCoordinator[Any], str], None]
    async_set_fn: Callable[[MammotionBaseUpdateCoordinator[Any]], Awaitable[None]] = (
        None
    )
    # For options the model gains once its cloud schema is known; ``options`` stays the full set.
    options_fn: Callable[[MammotionBaseUpdateCoordinator[Any]], list[str]] | None = None


@dataclass(frozen=True, kw_only=True)
class MammotionAsyncConfigSelectEntityDescription(MammotionBaseEntity, SelectEntity):
    """Describes Mammotion select entity with async functionality."""

    key: str
    options: list[str]
    get_fn: Callable[[MammotionBaseUpdateCoordinator[Any]], int | None]
    set_fn: Callable[[MammotionBaseUpdateCoordinator[Any], str], Awaitable[None]]
    # For options the device gains or loses at runtime; ``options`` stays the full set.
    options_fn: Callable[[MammotionBaseUpdateCoordinator[Any]], list[str]] | None = None


@dataclass(frozen=True, kw_only=True)
class MammotionSpinoSelectEntityDescription(SelectEntityDescription):
    """Describes a Mammotion Spino pool cleaner select entity."""

    options: list[str]
    current_fn: Callable[[PoolCleanerDevice], str]
    set_fn: Callable[[MammotionSpinoCoordinator, str], Awaitable[None]]


@dataclass(frozen=True, kw_only=True)
class MammotionRainProtectionSelectEntityDescription(SelectEntityDescription):
    """Describes a rain-protection select, read from ``mower_state.rain_protection``."""

    options: list[str]
    current_fn: Callable[[RainProtectionSettings], str | None]
    set_fn: Callable[[MammotionReportUpdateCoordinator, str], Awaitable[None]]
    available_fn: Callable[[RainProtectionSettings], bool] = lambda _: True


def _rain_protection_mode_option(settings: RainProtectionSettings) -> str | None:
    """Return the reported mode's option, or None while unread or for a mode HA does not know."""
    if settings.mode is None or settings.mode not in RainProtectionMode:
        return None
    return RainProtectionMode(settings.mode).name


def _in_sensor_mode(settings: RainProtectionSettings) -> bool:
    return settings.mode == RainProtectionMode.sensor


# Gated per device on DeviceType.supports_rain_protection_modes (X5, and the device proved it).
RAIN_PROTECTION_SELECT_ENTITIES: tuple[
    MammotionRainProtectionSelectEntityDescription, ...
] = (
    MammotionRainProtectionSelectEntityDescription(
        key="rain_protection_mode",
        options=[mode.name for mode in RainProtectionMode],
        current_fn=_rain_protection_mode_option,
        set_fn=lambda coordinator, value: coordinator.async_set_rain_protection_mode(
            RainProtectionMode[value]
        ),
    ),
    MammotionRainProtectionSelectEntityDescription(
        key="rain_protection_delay",
        options=[str(hours) for hours in RAIN_PROTECTION_DELAY_HOURS],
        # The app shows the delay only in Sensor mode; elsewhere it is not in force.
        current_fn=lambda settings: (
            str(settings.delay_hours) if _in_sensor_mode(settings) else None
        ),
        available_fn=_in_sensor_mode,
        set_fn=lambda coordinator, value: coordinator.async_set_rain_protection_delay(
            int(value)
        ),
    ),
)


def _rain_protection_supported(coordinator: MammotionReportUpdateCoordinator) -> bool:
    return DeviceType.supports_rain_protection_modes(
        coordinator.device_name,
        probed=coordinator.data.mower_state.rain_protection.supported,
    )


SPINO_SELECT_ENTITIES: tuple[MammotionSpinoSelectEntityDescription, ...] = (
    MammotionSpinoSelectEntityDescription(
        key="spino_wall_material",
        # UNKNOWN (-1) is a sentinel for an unreported value, not a user choice.
        options=[
            material.name.lower()
            for material in WallMaterial
            if material is not WallMaterial.UNKNOWN
        ],
        current_fn=lambda spino_data: spino_data.pool_state.wall_material.name.lower(),
        set_fn=lambda coordinator, value: coordinator.async_set_wall_material(
            WallMaterial[value.upper()].value
        ),
    ),
    MammotionSpinoSelectEntityDescription(
        key="spino_bottom_type",
        # UNKNOWN (-1) is a sentinel for an unreported value, not a user choice.
        options=[
            bottom.name.lower()
            for bottom in PoolBottomType
            if bottom is not PoolBottomType.UNKNOWN
        ],
        current_fn=lambda spino_data: spino_data.pool_state.bottom_type.name.lower(),
        set_fn=lambda coordinator, value: coordinator.async_set_bottom_type(
            PoolBottomType[value.upper()].value
        ),
    ),
)


AUDIO_SELECT_ENTITIES: tuple[MammotionAsyncConfigSelectEntityDescription, ...] = (
    MammotionAsyncConfigSelectEntityDescription(
        key="voice_gender",
        options=["man", "woman"],
        get_fn=lambda coordinator: coordinator.data.mower_state.audio.sex,
        set_fn=lambda coordinator, value: coordinator.async_set_voice_gender(
            value.upper()
        ),
    ),
)


def _turning_mode_options(
    coordinator: MammotionBaseUpdateCoordinator[Any],
) -> list[str]:
    """U-turn is listed for firmware the cloud says has it, or a mower already using it."""
    device = coordinator.data
    has_u_turn = (
        device.supports_u_turn()
        or device.mower_state.turning_mode == TurningMode.u_turn
    )
    return [
        mode.name
        for mode in TurningMode
        if mode is not TurningMode.u_turn or has_u_turn
    ]


def _lap_options(
    modes: type[BorderPatrolMode | ObstacleLapsMode],
    code: WorkSettingCode,
    coordinator: MammotionBaseUpdateCoordinator[Any],
) -> list[str]:
    """Auto is listed only where the model's schema offers it, as in the app."""
    return [
        mode.name
        for mode in modes
        if mode is not modes.auto or coordinator.offers_auto_laps(code)
    ]


ASYNC_SELECT_ENTITIES: tuple[MammotionAsyncConfigSelectEntityDescription, ...] = (
    MammotionAsyncConfigSelectEntityDescription(
        key="traversal_mode",
        options=[mode.name for mode in TraversalMode],
        get_fn=lambda coordinator: coordinator.data.mower_state.traversal_mode,
        set_fn=lambda coordinator, value: coordinator.async_set_traversal_mode(
            TraversalMode[value].value
        ),
    ),
    MammotionAsyncConfigSelectEntityDescription(
        key="turning_mode",
        options=[mode.name for mode in TurningMode],
        options_fn=_turning_mode_options,
        get_fn=lambda coordinator: coordinator.data.mower_state.turning_mode,
        set_fn=lambda coordinator, value: coordinator.async_set_turning_mode(
            TurningMode[value].value
        ),
    ),
)

# Gated per device on DeviceType.supports_wildlife_safety (device family + firmware).
WILDLIFE_SAFETY_SELECT_ENTITY = MammotionAsyncConfigSelectEntityDescription(
    key="wildlife_safety",
    options=[mode.name for mode in WildlifeSafety],
    get_fn=lambda coordinator: (
        WildlifeSafety.off.value
        if coordinator.data.mower_state.animal_protection.status == 0
        else coordinator.data.mower_state.animal_protection.mode
    ),
    set_fn=lambda coordinator, value: coordinator.async_set_wildlife_safety(
        WildlifeSafety[value].value
    ),
)

BLADE_SPEED_CONFIG_SELECT_ENTITIES: tuple[
    MammotionAsyncConfigSelectEntityDescription, ...
] = (
    MammotionAsyncConfigSelectEntityDescription(
        key="cutter_mode",
        options=[mode.name for mode in CuttingSpeedMode],
        get_fn=lambda coordinator: coordinator.data.mower_state.cutter_mode,
        set_fn=lambda coordinator, value: coordinator.async_set_cutter_speed(
            CuttingSpeedMode[value].value
        ),
    ),
)


SELECT_ENTITIES: tuple[MammotionConfigSelectEntityDescription, ...] = (
    MammotionConfigSelectEntityDescription(
        key="channel_mode",
        options=[mode.name for mode in CuttingMode],
        set_fn=lambda coordinator, value: setattr(
            coordinator.operation_settings, "channel_mode", CuttingMode[value].value
        ),
    ),
    MammotionConfigSelectEntityDescription(
        key="mowing_laps",
        options=[mode.name for mode in BorderPatrolMode],
        options_fn=partial(_lap_options, BorderPatrolMode, WorkSettingCode.edge_mode),
        set_fn=lambda coordinator, value: setattr(
            coordinator.operation_settings, "mowing_laps", BorderPatrolMode[value].value
        ),
    ),
    MammotionConfigSelectEntityDescription(
        key="obstacle_laps",
        options=[mode.name for mode in ObstacleLapsMode],
        options_fn=partial(
            _lap_options, ObstacleLapsMode, WorkSettingCode.obstacle_edge_mode
        ),
        set_fn=lambda coordinator, value: setattr(
            coordinator.operation_settings,
            "obstacle_laps",
            ObstacleLapsMode[value].value,
        ),
    ),
    MammotionConfigSelectEntityDescription(
        key="border_mode",
        options=[order.name for order in MowOrder],
        set_fn=lambda coordinator, value: setattr(
            coordinator.operation_settings, "border_mode", MowOrder[value].value
        ),
    ),
)

LUBA1_SELECT_ENTITIES: tuple[MammotionConfigSelectEntityDescription, ...] = (
    MammotionConfigSelectEntityDescription(
        key="cutting_angle_mode",
        options=[
            angle_type.name
            for angle_type in PathAngleSetting
            if angle_type != PathAngleSetting.random_angle
        ],
        set_fn=lambda coordinator, value: setattr(
            coordinator.operation_settings, "toward_mode", PathAngleSetting[value].value
        ),
    ),
)

LUBA_PRO_SELECT_ENTITIES: tuple[MammotionConfigSelectEntityDescription, ...] = (
    MammotionConfigSelectEntityDescription(
        key="cutting_angle_mode",
        options=[angle_type.name for angle_type in PathAngleSetting],
        set_fn=lambda coordinator, value: setattr(
            coordinator.operation_settings, "toward_mode", PathAngleSetting[value].value
        ),
    ),
)


def _device_firmware_version(device_state: object | None) -> str:
    """Return the runtime device firmware version, or "" when unknown.

    Firmware lives on the runtime device state (MowerDevice/RTK/Pool), reached via
    the coordinator's data — NOT on ``mower.device``, which is the Aliyun
    list/binding response model and has no ``device_firmwares``. Coordinator data
    can also be ``None`` or a bare ``Device`` before telemetry arrives, so default
    to "" (DetectionStrategy.for_device treats empty as the new-firmware options).
    """
    device_firmwares = getattr(device_state, "device_firmwares", None)
    return device_firmwares.device_version if device_firmwares is not None else ""


# Define the setup entry function
def _set_bypass_mode(
    options: list[DetectionStrategy],
    coordinator: MammotionBaseUpdateCoordinator[Any],
    value: str,
) -> None:
    """Store the ultra_wave value the device uses for the chosen label key."""
    coordinator.operation_settings.ultra_wave = DetectionStrategy.from_option_key(
        value, options
    ).value


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MammotionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Mammotion select entity."""
    mammotion_devices = entry.runtime_data.mowers

    for mower in mammotion_devices:
        entities: list[SelectEntity] = []

        entities.extend(
            MammotionConfigSelectEntity(mower.reporting_coordinator, entity_description)
            for entity_description in SELECT_ENTITIES
        )

        if DeviceType.is_luba_pro(mower.device.device_name):
            entities.extend(
                MammotionAsyncConfigSelectEntity(
                    mower.reporting_coordinator, entity_description
                )
                for entity_description in AUDIO_SELECT_ENTITIES
            )

        entities.extend(
            MammotionAsyncConfigSelectEntity(
                mower.reporting_coordinator, entity_description
            )
            for entity_description in ASYNC_SELECT_ENTITIES
        )

        if DeviceType.supports_wildlife_safety(
            mower.device.device_name,
            _device_firmware_version(mower.reporting_coordinator.data),
        ):
            entities.append(
                MammotionAsyncConfigSelectEntity(
                    mower.reporting_coordinator, WILDLIFE_SAFETY_SELECT_ENTITY
                )
            )

        # Options are the app's label keys, not the protocol member names: the
        # same value reads differently depending on which list the device has
        # (value 1 is "Slow touch" beside a 0, and the off position without one).
        bypass_options = DetectionStrategy.for_device(
            mower.device.device_name,
            _device_firmware_version(mower.reporting_coordinator.data),
        )
        bypass_mode_desc = MammotionConfigSelectEntityDescription(
            key="bypass_mode",
            options=[s.option_key(bypass_options) for s in bypass_options],
            # The list is bound here, not closed over: the description outlives
            # this loop iteration and a closure would read the last mower's list.
            set_fn=partial(_set_bypass_mode, bypass_options),
            async_set_fn=lambda coordinator: coordinator.async_change_bypass_if_working(
                priority=Priority.USER
            ),
        )
        entities.append(
            MammotionConfigSelectEntity(mower.reporting_coordinator, bypass_mode_desc)
        )

        if DeviceType.is_luba1(mower.device.device_name):
            entities.extend(
                MammotionConfigSelectEntity(
                    mower.reporting_coordinator, entity_description
                )
                for entity_description in LUBA1_SELECT_ENTITIES
            )
        else:
            entities.extend(
                MammotionConfigSelectEntity(
                    mower.reporting_coordinator, entity_description
                )
                for entity_description in LUBA_PRO_SELECT_ENTITIES
            )

        if DeviceType.is_support_blade_speed(mower.device.device_name):
            entities.extend(
                MammotionAsyncConfigSelectEntity(
                    mower.reporting_coordinator, entity_description
                )
                for entity_description in BLADE_SPEED_CONFIG_SELECT_ENTITIES
            )

        async_add_entities(entities)

        async_add_when_supported(
            entry,
            mower.reporting_coordinator,
            supported=partial(_rain_protection_supported, mower.reporting_coordinator),
            descriptions=RAIN_PROTECTION_SELECT_ENTITIES,
            build=partial(
                MammotionRainProtectionSelectEntity, mower.reporting_coordinator
            ),
            async_add_entities=async_add_entities,
        )

    for spino in entry.runtime_data.spino:
        # Which cleaning modes exist is a property of the model, so this one is
        # built per device rather than sitting in the static tuple.  OFF and
        # UNKNOWN are reported states, not modes a user can start, and
        # ``for_device`` already leaves them out.
        work_mode_desc = MammotionSpinoSelectEntityDescription(
            key="spino_work_mode",
            options=[
                mode.name.lower()
                for mode in SpinoWorkMode.for_device(
                    spino.coordinator.device_name,
                    spino.coordinator.device.product_key,
                )
            ],
            current_fn=lambda spino_data: spino_data.pool_state.work_mode.name.lower(),
            set_fn=lambda coordinator, value: coordinator.async_set_work_mode(
                SpinoWorkMode[value.upper()].value
            ),
        )
        async_add_entities(
            MammotionSpinoSelectEntity(spino.coordinator, entity_description)
            for entity_description in (work_mode_desc, *SPINO_SELECT_ENTITIES)
        )


# Define the select entity class with entity_category: config
class MammotionConfigSelectEntity(MammotionBaseEntity, SelectEntity, RestoreEntity):
    """Representation of a Mammotion select entities."""

    _attr_entity_category = EntityCategory.CONFIG

    entity_description: MammotionConfigSelectEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MammotionReportUpdateCoordinator,
        entity_description: MammotionConfigSelectEntityDescription,
    ) -> None:
        """Initialize the config select entity."""
        super().__init__(coordinator, entity_description.key)
        self.coordinator = coordinator
        self.entity_description = entity_description
        self._attr_translation_key = entity_description.key
        self._attr_options = self._available_options()
        self._attr_current_option = entity_description.options[0]
        self.entity_description.set_fn(self.coordinator, self._attr_current_option)

    def _available_options(self) -> list[str]:
        """Return the options this device offers right now."""
        if options_fn := self.entity_description.options_fn:
            return options_fn(self.coordinator)
        return self.entity_description.options

    @callback
    def _handle_coordinator_update(self) -> None:
        """Pick up options the model gained or lost, such as Auto laps."""
        self._attr_options = self._available_options()
        if self._attr_current_option not in self._attr_options:
            self._attr_current_option = self._attr_options[0]
            self.entity_description.set_fn(self.coordinator, self._attr_current_option)
        super()._handle_coordinator_update()

    async def async_select_option(self, option: str) -> None:
        """Select an option."""
        self._attr_current_option = option
        self.entity_description.set_fn(self.coordinator, option)
        if self.entity_description.async_set_fn is not None:
            await self.entity_description.async_set_fn(self.coordinator)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Restore last state."""
        await super().async_added_to_hass()
        if (state := await self.async_get_last_state()) is not None:
            if state.state in self._attr_options:
                self._attr_current_option = state.state
                self.entity_description.set_fn(
                    self.coordinator, self._attr_current_option
                )


# Define the select entity class with entity_category: config
class MammotionAsyncConfigSelectEntity(
    MammotionBaseEntity, SelectEntity, RestoreEntity
):
    """Representation of a Mammotion select entities."""

    _attr_entity_category = EntityCategory.CONFIG

    entity_description: MammotionAsyncConfigSelectEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MammotionReportUpdateCoordinator,
        entity_description: MammotionAsyncConfigSelectEntityDescription,
    ) -> None:
        """Initialize the async config select entity."""
        super().__init__(coordinator, entity_description.key)
        self.coordinator = coordinator
        self.entity_description = entity_description
        self._attr_translation_key = entity_description.key
        self._attr_options = self._available_options()
        self._attr_current_option = self._resolve_option()

    def _available_options(self) -> list[str]:
        """Return the options this device offers right now."""
        if options_fn := self.entity_description.options_fn:
            return options_fn(self.coordinator)
        return self.entity_description.options

    def _resolve_option(self) -> str:
        """Return the current option, falling back to the first if the index is out of range."""
        if callable(self.entity_description.get_fn):
            idx = self.entity_description.get_fn(self.coordinator)
            if 0 <= idx < len(self._attr_options):
                return self._attr_options[idx]
        return self._attr_options[0]

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_options = self._available_options()
        self._attr_current_option = self._resolve_option()
        super()._handle_coordinator_update()

    async def async_select_option(self, option: str) -> None:
        """Select an option."""
        self._attr_current_option = option
        await self.entity_description.set_fn(self.coordinator, option)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Restore last state."""
        await super().async_added_to_hass()
        if (state := await self.async_get_last_state()) is not None:
            if state.state in self._attr_options:
                self._attr_current_option = state.state

    async def async_update(self) -> None:
        """Update entity state from coordinator."""
        self._attr_options = self._available_options()
        self._attr_current_option = self._resolve_option()
        self.async_write_ha_state()


class MammotionRainProtectionSelectEntity(MammotionBaseEntity, SelectEntity):
    """A rain-protection select; unknown until the device has been read."""

    _attr_entity_category = EntityCategory.CONFIG

    coordinator: MammotionReportUpdateCoordinator
    entity_description: MammotionRainProtectionSelectEntityDescription

    def __init__(
        self,
        coordinator: MammotionReportUpdateCoordinator,
        entity_description: MammotionRainProtectionSelectEntityDescription,
    ) -> None:
        """Initialize the rain-protection select."""
        super().__init__(coordinator, entity_description.key)
        self.entity_description = entity_description
        self._attr_translation_key = entity_description.key
        self._attr_options = entity_description.options

    @property
    def _settings(self) -> RainProtectionSettings:
        return self.coordinator.data.mower_state.rain_protection

    @property
    def available(self) -> bool:
        """Return whether the setting is in force; the delay only is in Sensor mode."""
        return super().available and self.entity_description.available_fn(
            self._settings
        )

    @property
    def current_option(self) -> str | None:
        """Return the reported option, or None while unread."""
        return self.entity_description.current_fn(self._settings)

    async def async_select_option(self, option: str) -> None:
        """Write the option; the state follows the library's applied values."""
        await self.entity_description.set_fn(self.coordinator, option)


class MammotionSpinoSelectEntity(MammotionBaseSpinoEntity, SelectEntity):
    """Representation of a Mammotion Spino pool cleaner select entity."""

    _attr_entity_category = EntityCategory.CONFIG

    entity_description: MammotionSpinoSelectEntityDescription

    def __init__(
        self,
        coordinator: MammotionSpinoCoordinator,
        entity_description: MammotionSpinoSelectEntityDescription,
    ) -> None:
        """Initialize the Spino select entity."""
        super().__init__(coordinator, entity_description.key)
        self.entity_description = entity_description
        self._attr_translation_key = entity_description.key
        self._attr_options = entity_description.options

    @property
    def current_option(self) -> str | None:
        """Return the currently selected option.

        A docked Spino reports work mode OFF on most heartbeats, so the device
        regularly reports a value that is not a selectable option; return None
        rather than an option HA would reject.
        """
        current = self.entity_description.current_fn(self.coordinator.data)
        return current if current in self.entity_description.options else None

    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        await self.entity_description.set_fn(self.coordinator, option)
        await self.coordinator.async_request_refresh()
