"""Mammotion image entities."""

from __future__ import annotations

from functools import partial
from typing import Any

from homeassistant.components.image import ImageEntity, ImageEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util
from pymammotion.data.model.generate_geojson import texture_map_corners
from pymammotion.data.model.texture_map import TextureMap, TextureMapError
from pymammotion.http.model.http import RateLimitedError
from pymammotion.utility.device_type import DeviceType

from . import MammotionConfigEntry
from .const import COMMAND_EXCEPTIONS, EXPIRED_CREDENTIAL_EXCEPTIONS, LOGGER
from .coordinator import MammotionReportUpdateCoordinator
from .entity import (
    MammotionBaseEntity,
    async_add_when_supported,
    device_firmware_version,
)
from .geojson_utils import apply_coord

#: Least seconds between downloads, so a failing one is not retried on every report.
_FETCH_COOLDOWN = 300

REAL_VIEW = ImageEntityDescription(key="real_view", translation_key="real_view")


def _supports_real_view(coordinator: MammotionReportUpdateCoordinator) -> bool:
    """Return whether the mower's model and firmware build a Real View map."""
    return coordinator.data is not None and DeviceType.supports_texture_map(
        coordinator.device_name,
        device_firmware_version(coordinator.data),
        coordinator.device.product_key,
        coordinator.data.mower_state.internal_model,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MammotionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Mammotion image entities; the cloud holds the images, so BLE-only mowers get none."""
    for mower in entry.runtime_data.mowers:
        if not mower.device.iot_id:
            continue
        coordinator = mower.reporting_coordinator
        async_add_when_supported(
            entry,
            coordinator,
            supported=partial(_supports_real_view, coordinator),
            descriptions=(REAL_VIEW,),
            build=partial(MammotionRealViewImageEntity, coordinator),
            async_add_entities=async_add_entities,
        )


class MammotionRealViewImageEntity(MammotionBaseEntity, ImageEntity):
    """The mower's top-down photo of the lawn, which the app calls Real View."""

    coordinator: MammotionReportUpdateCoordinator
    _attr_content_type = "image/jpeg"
    _unrecorded_attributes = frozenset({"corners"})

    def __init__(
        self,
        coordinator: MammotionReportUpdateCoordinator,
        entity_description: ImageEntityDescription,
    ) -> None:
        """Initialize the image entity."""
        MammotionBaseEntity.__init__(self, coordinator, entity_description.key)
        ImageEntity.__init__(self, coordinator.hass)
        self.entity_description = entity_description
        self._texture: TextureMap | None = None
        self._fetched_hash: str | None = None
        self._fetch_debouncer = Debouncer(
            coordinator.hass,
            LOGGER,
            cooldown=_FETCH_COOLDOWN,
            immediate=True,
            function=self._async_fetch_texture,
            background=True,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return where the image lies: [lon, lat] corners clockwise from the top left."""
        if self._texture is None:
            return None
        return {
            "corners": [
                apply_coord(
                    corner,
                    corner[1],
                    self.coordinator.map_offset_lat,
                    self.coordinator.map_offset_lon,
                )
                for corner in texture_map_corners(
                    self._texture.meta, self.coordinator.data.location.RTK
                )
            ]
        }

    async def async_image(self) -> bytes | None:
        """Return the JPEG."""
        return self._texture.image if self._texture else None

    async def async_added_to_hass(self) -> None:
        """Fetch the image the cloud already holds."""
        await super().async_added_to_hass()
        self.async_on_remove(self._fetch_debouncer.async_shutdown)
        self._async_request_changed_texture()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow the texture hash the mower reports."""
        self._async_request_changed_texture()
        super()._handle_coordinator_update()

    @property
    def _reported_hash(self) -> str:
        return self.coordinator.data.report_data.work.texture_map_info.file_hash

    @property
    def _has_map(self) -> bool:
        locations = self.coordinator.data.report_data.locations
        return bool(locations and locations[0].bol_hash)

    @callback
    def _async_request_changed_texture(self) -> None:
        """Fetch when the reported hash is not the one held; a mower without a map has no image."""
        if not self._has_map:
            self._async_set_texture(None)
            self._fetched_hash = None
        elif (
            self._reported_hash != self._fetched_hash
            and self.coordinator.cloud_http_usable
        ):
            self._fetch_debouncer.async_schedule_call()

    async def _async_fetch_texture(self) -> None:
        """Download the current texture, keeping the held one when that fails."""
        if (file_hash := self._reported_hash) == self._fetched_hash:
            return
        try:
            texture = await self.coordinator.manager.fetch_texture_map(
                self.coordinator.device_name
            )
        except (
            *COMMAND_EXCEPTIONS,
            *EXPIRED_CREDENTIAL_EXCEPTIONS,
            RateLimitedError,
            TextureMapError,
        ) as exc:
            LOGGER.debug(
                "%s: Real View map not fetched: %s", self.coordinator.device_name, exc
            )
            return
        if not self._has_map:  # deleted during the download
            return
        self._fetched_hash = file_hash
        self._async_set_texture(texture)
        self.async_write_ha_state()

    @callback
    def _async_set_texture(self, texture: TextureMap | None) -> None:
        """Hold *texture*, dating the image only when it changed."""
        if texture == self._texture:
            return
        self._texture = texture
        self._attr_image_last_updated = dt_util.utcnow() if texture else None
