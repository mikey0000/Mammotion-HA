"""Set up a real BLE-only entry over a spec'd client, with no mower I/O.

``ble_only_platforms`` patches in the client, keeps only the platforms under test and
skips the device bring-up; ``async_set_up_ble_only_entry`` then runs the real
``async_setup_entry``.  The client keeps the device record setup hands it, and a
handle's ``restore_device`` replaces that record as the real handle does.
"""

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any
from unittest.mock import MagicMock, create_autospec, patch

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from pymammotion.client import MammotionClient
from pymammotion.data.model.device import MowingDevice
from pymammotion.device.handle import DeviceHandle
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.mammotion as integration
from custom_components.mammotion.const import (
    CONF_BLE_DEVICES,
    CONF_HAS_CLOUD_ACCOUNT,
    DOMAIN,
)

MOWER_MAC = "aa:bb:cc:dd:ee:ff"


def ble_only_client() -> MagicMock:
    """Return a spec'd client that keeps the device records setup hands it."""
    records: dict[str, MowingDevice] = {}
    handles: dict[str, MagicMock] = {}

    def _handle(name: str) -> MagicMock:
        if name not in handles:
            handle = create_autospec(DeviceHandle, instance=True)
            handle.device_name = name
            handle.restore_device.side_effect = partial(records.__setitem__, name)
            handles[name] = handle
        return handles[name]

    async def _add_ble_only_device(
        *, device_name: str, initial_device: MowingDevice, **_kwargs: Any
    ) -> None:
        records.setdefault(device_name, initial_device)

    client = create_autospec(MammotionClient, instance=True)
    client.mower.side_effect = _handle
    client.add_ble_only_device.side_effect = _add_ble_only_device
    client.get_device_by_name.side_effect = records.get
    client.to_cache.return_value = {}
    client.aliyun_device_list = []
    client.mammotion_device_list = []
    return client


@contextmanager
def ble_only_platforms(*platforms: Platform) -> Iterator[None]:
    """Patch in a fresh BLE-only client per setup, load only *platforms*, skip the bring-up."""
    with (
        patch.object(integration, "MammotionClient", autospec=True) as client_cls,
        patch.object(integration, "PLATFORMS", list(platforms)),
        patch.object(integration, "_async_bring_up_devices", autospec=True),
    ):
        client_cls.side_effect = lambda **_kwargs: ble_only_client()
        yield


@contextmanager
def cloud_identity() -> Iterator[None]:
    """Give the mowers set up inside the ``iot_id`` a cloud account's mower has."""
    build = integration._create_ble_only_device
    with patch.object(
        integration,
        "_create_ble_only_device",
        side_effect=lambda name: dataclasses.replace(build(name), iot_id="iot-1"),
    ):
        yield


async def async_set_up_ble_only_entry(
    hass: HomeAssistant, name: str
) -> MockConfigEntry:
    """Set up a BLE-only entry for the mower *name* and wait for it to settle."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=name,
        data={CONF_HAS_CLOUD_ACCOUNT: False, CONF_BLE_DEVICES: {name: MOWER_MAC}},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
