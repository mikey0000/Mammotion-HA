"""The Real View image entity: when it exists, when it downloads and what it keeps.

The real entry runs only the ``image`` platform over a spec'd client whose
``fetch_texture_map`` stands in for the cloud; snapshots arrive through the report
coordinator's ``async_set_updated_data`` as pushed frames do at runtime.
"""

import asyncio
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectionError
from ble_only_entry_support import (
    async_set_up_ble_only_entry,
    ble_only_platforms,
    cloud_identity,
)
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant, State
from homeassistant.setup import async_setup_component
from pymammotion.data.model.report_info import LocationData
from pymammotion.data.model.texture_map import (
    TextureMap,
    TextureMapError,
    TextureMapMeta,
)
from pymammotion.http.model.http import RateLimitedError
from pymammotion.transport.base import ReLoginRequiredError
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.mammotion.coordinator import MammotionReportUpdateCoordinator

_MOWER = "Luba-VA123456"
_SUPPORTED = "2.3.29.0"
_COOLDOWN = timedelta(seconds=301)


def _texture(image: bytes = b"\xff\xd8\xff first") -> TextureMap:
    return TextureMap(
        image,
        TextureMapMeta(
            top_left=[0.0, 20.0],
            top_right=[10.0, 20.0],
            bottom_right=[10.0, 0.0],
            bottom_left=[0.0, 0.0],
        ),
    )


@dataclass
class _Mower:
    """A loaded mower whose reports the test pushes."""

    hass: HomeAssistant
    coordinator: MammotionReportUpdateCoordinator

    @property
    def fetch(self) -> AsyncMock:
        """The cloud download the entity asks for."""
        fetch: AsyncMock = self.coordinator.manager.fetch_texture_map
        return fetch

    @property
    def state(self) -> State | None:
        """The image entity's state, None while it does not exist."""
        states = self.hass.states.async_all(Platform.IMAGE)
        return states[0] if states else None

    async def push(
        self,
        *,
        firmware: str = _SUPPORTED,
        file_hash: str = "",
        bol_hash: int = 77,
        internal_model: str = "",
    ) -> None:
        """Deliver a report carrying these values."""
        record = self.coordinator.manager.get_device_by_name(
            self.coordinator.device_name
        )
        assert record is not None
        record.device_firmwares.device_version = firmware
        record.mower_state.internal_model = internal_model
        record.report_data.locations = [LocationData(bol_hash=bol_hash)]
        record.report_data.work.texture_map_info.file_hash = file_hash
        record.location.RTK.latitude = math.radians(45.0)
        record.location.RTK.longitude = math.radians(9.0)
        self.coordinator.async_set_updated_data(record)
        await self.hass.async_block_till_done(wait_background_tasks=True)


async def _async_load(hass: HomeAssistant, name: str = _MOWER) -> _Mower:
    entry = await async_set_up_ble_only_entry(hass, name)
    (mower,) = entry.runtime_data.mowers
    coordinator = mower.reporting_coordinator
    coordinator.manager.reauth_required = None
    # A fresh object per download, as the library returns.
    coordinator.manager.fetch_texture_map.side_effect = lambda _name: _texture()
    return _Mower(hass, coordinator)


@pytest.fixture
async def mower(hass: HomeAssistant) -> AsyncIterator[_Mower]:
    """Load a cloud mower that has not reported yet."""
    with ble_only_platforms(Platform.IMAGE), cloud_identity():
        yield await _async_load(hass)


async def test_real_view_appears_with_the_image_once_the_firmware_supports_it(
    mower: _Mower,
) -> None:
    """The firmware often arrives after the platform set up."""
    await mower.push(firmware="2.3.28.99")
    assert mower.state is None

    await mower.push()

    assert mower.state is not None
    assert mower.state.state != STATE_UNKNOWN
    mower.fetch.assert_awaited_once_with(_MOWER)


@pytest.mark.parametrize(
    ("name", "internal_model", "exists"),
    [
        pytest.param("Yuka-MV123456", "50", True, id="yuka-mini-2-vision-700"),
        pytest.param("Yuka-MV123456", "49", False, id="yuka-mini-2-vision-500"),
        pytest.param("Luba-VS123456", "", False, id="luba-2"),
    ],
)
async def test_real_view_exists_only_on_the_models_that_build_it(
    hass: HomeAssistant, name: str, internal_model: str, exists: bool
) -> None:
    """The app offers it by model, and by internal model on the YUKA mini 2 Vision."""
    with ble_only_platforms(Platform.IMAGE), cloud_identity():
        mower = await _async_load(hass, name)
        await mower.push(internal_model=internal_model)

    assert (mower.state is not None) is exists


async def test_a_mower_without_a_cloud_identity_gets_no_image_entity(
    hass: HomeAssistant,
) -> None:
    """The images live in the cloud, so a BLE-only mower has none to show."""
    with ble_only_platforms(Platform.IMAGE):
        mower = await _async_load(hass)
        await mower.push()

    assert mower.state is None
    mower.fetch.assert_not_awaited()


async def test_the_image_is_served_as_a_jpeg(
    hass: HomeAssistant, mower: _Mower, hass_client: ClientSessionGenerator
) -> None:
    """The frontend reads the picture through the image proxy."""
    assert await async_setup_component(hass, "http", {})
    await mower.push()
    assert mower.state is not None

    client = await hass_client()
    response = await client.get(f"/api/image_proxy/{mower.state.entity_id}")

    assert response.status == HTTPStatus.OK
    assert response.content_type == "image/jpeg"
    assert await response.read() == _texture().image


async def test_the_corners_carry_the_map_offset(mower: _Mower) -> None:
    """The offset the user calibrated moves the image with the rest of the map."""
    # 0.001 degrees each way at the integration's 111,111 m per degree.
    mower.coordinator.map_offset_lat = 111.111
    mower.coordinator.map_offset_lon = 111.111 * math.cos(math.radians(45.0))
    await mower.push()
    assert mower.state is not None

    top_left, top_right, bottom_right, bottom_left = mower.state.attributes["corners"]

    assert bottom_left == pytest.approx([9.001, 45.001], abs=1e-6)
    assert bottom_right[0] > bottom_left[0]
    assert top_left[1] > bottom_left[1]
    assert top_right == pytest.approx([bottom_right[0], top_left[1]])


async def test_a_repeated_hash_downloads_nothing_and_a_new_one_replaces_the_image(
    mower: _Mower, freezer: FrozenDateTimeFactory
) -> None:
    """Reports arrive every few seconds; only a changed hash is worth a download."""
    await mower.push(file_hash="a")
    first = mower.state
    freezer.tick(_COOLDOWN)
    async_fire_time_changed(mower.hass)
    await mower.push(file_hash="a")
    assert mower.fetch.await_count == 1

    mower.fetch.side_effect = lambda _name: _texture(b"\xff\xd8\xff second")
    await mower.push(file_hash="b")

    assert mower.fetch.await_count == 2
    assert first is not None and mower.state is not None
    assert mower.state.state > first.state


async def test_the_same_image_under_a_new_hash_keeps_its_date(
    mower: _Mower, freezer: FrozenDateTimeFactory
) -> None:
    """The first report may carry no hash, so the held image can be fetched twice."""
    await mower.push(file_hash="")
    first = mower.state
    freezer.tick(_COOLDOWN)
    async_fire_time_changed(mower.hass)

    await mower.push(file_hash="a")

    assert mower.fetch.await_count == 2
    assert first is not None and mower.state is not None
    assert mower.state.state == first.state


async def test_a_deleted_texture_clears_the_image(
    mower: _Mower, freezer: FrozenDateTimeFactory
) -> None:
    """The library answers None only when the cloud holds no texture."""
    await mower.push(file_hash="a")
    freezer.tick(_COOLDOWN)
    async_fire_time_changed(mower.hass)
    mower.fetch.side_effect = None
    mower.fetch.return_value = None

    await mower.push(file_hash="b")

    assert mower.state is not None
    assert mower.state.state == STATE_UNKNOWN
    assert "corners" not in mower.state.attributes


async def test_a_deleted_map_clears_the_image_without_asking_the_cloud(
    mower: _Mower,
) -> None:
    """A zero map hash is a mower with no areas, where the app drops the layer too."""
    await mower.push(file_hash="a")

    await mower.push(file_hash="a", bol_hash=0)

    assert mower.state is not None
    assert mower.state.state == STATE_UNKNOWN
    assert mower.fetch.await_count == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(TextureMapError("bad archive"), id="unusable"),
        pytest.param(ClientConnectionError("down"), id="network"),
        pytest.param(ReLoginRequiredError("acct", "expired"), id="login"),
        pytest.param(RateLimitedError("oauth2/token", 60), id="rate-limited"),
    ],
)
async def test_a_failed_download_keeps_the_image_and_is_retried_after_the_cooldown(
    mower: _Mower, freezer: FrozenDateTimeFactory, error: Exception
) -> None:
    """A failure says nothing about the texture, and must not hammer the cloud."""
    await mower.push(file_hash="a")
    first = mower.state
    freezer.tick(_COOLDOWN)
    async_fire_time_changed(mower.hass)
    mower.fetch.side_effect = error
    await mower.push(file_hash="b")
    await mower.push(file_hash="b")
    assert mower.fetch.await_count == 2
    assert first is not None and mower.state is not None
    assert mower.state.state == first.state

    mower.fetch.side_effect = lambda _name: _texture(b"\xff\xd8\xff second")
    freezer.tick(_COOLDOWN)
    async_fire_time_changed(mower.hass)
    await mower.hass.async_block_till_done(wait_background_tasks=True)

    assert mower.fetch.await_count == 3
    assert mower.state.state > first.state


async def test_nothing_is_downloaded_while_the_login_needs_renewing(
    mower: _Mower,
) -> None:
    """The account's cloud calls stop once its login is refused."""
    mower.coordinator.manager.reauth_required = "refused"

    await mower.push(file_hash="a")

    mower.fetch.assert_not_awaited()
    assert mower.state is not None
    assert mower.state.state == STATE_UNKNOWN


async def test_a_map_deleted_during_the_download_leaves_no_image(
    mower: _Mower,
) -> None:
    """The late answer describes a lawn the mower no longer holds."""
    started, release = asyncio.Event(), asyncio.Event()

    async def _slow_fetch(_name: str) -> TextureMap:
        started.set()
        await release.wait()
        return _texture()

    mower.fetch.side_effect = _slow_fetch
    record = mower.coordinator.data
    record.device_firmwares.device_version = _SUPPORTED
    record.report_data.locations = [LocationData(bol_hash=77)]
    mower.coordinator.async_set_updated_data(record)
    await asyncio.wait_for(started.wait(), 1)

    record.report_data.locations = [LocationData(bol_hash=0)]
    mower.coordinator.async_set_updated_data(record)
    release.set()
    await mower.hass.async_block_till_done(wait_background_tasks=True)

    assert mower.state is not None
    assert mower.state.state == STATE_UNKNOWN
