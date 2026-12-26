"""With a BLE mower, a cloud restore that fails at setup is retried by the integration.

Without one, Home Assistant retries the setup itself (``test_init_cloud_login``).
A BLE mower keeps the entry useful, so it loads without the cloud, shows a repair,
and retries at growing intervals for as long as it takes through
``restore_credentials``, the cached refresh-token path, never
``login_and_initiate_cloud``.  A retry that succeeds reloads the entry, which is what
builds the cloud devices' coordinators and entities.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest
from cloud_login_support import (
    ACCOUNT,
    login_issue,
    make_cloud_client,
    make_cloud_entry,
    reauth_flows,
    serve_client,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pymammotion.device.handle import DeviceHandle
from pymammotion.transport.base import ReLoginRequiredError, TransportType
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.mammotion.const import CONF_AEP_DATA

pytestmark = pytest.mark.usefixtures("enable_bluetooth")

_RETRY_INTERVAL = timedelta(minutes=15)
_WAITS = [timedelta(hours=hours) for hours in (0.25, 0.5, 1, 2, 4, 8, 12)]
_CALLBACK_TIMEOUT = 1.0


def _outage() -> ConnectionError:
    return ConnectionError("oauth2/token answered HTTP 503")


def _rejected() -> ReLoginRequiredError:
    return ReLoginRequiredError(ACCOUNT, "refresh token rejected")


@pytest.fixture
def patched_client() -> Iterator[list[MagicMock]]:
    """Hand every setup (including one a reload starts) the client in the yielded slot."""
    slot: list[MagicMock] = []
    with serve_client(slot):
        yield slot


@pytest.fixture
async def unload_after(hass: HomeAssistant) -> AsyncIterator[list[MockConfigEntry]]:
    """Unload what the test set up, so no retry timer outlives it."""
    entries: list[MockConfigEntry] = []
    yield entries
    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


async def _setup(
    hass: HomeAssistant,
    slot: list[MagicMock],
    client: MagicMock,
    entries: list[MockConfigEntry],
) -> MockConfigEntry:
    slot[:] = [client]
    entry = make_cloud_entry(hass, ble=True)
    entries.append(entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _advance(hass: HomeAssistant, periods: int = 1) -> None:
    """Move the clock on by *periods* retry intervals, letting each retry finish."""
    for _ in range(periods):
        async_fire_time_changed(hass, dt_util.utcnow() + _RETRY_INTERVAL)
        await hass.async_block_till_done()


async def _wait_for_retry(hass: HomeAssistant, client: MagicMock) -> timedelta:
    """Return the wait before the next retry, having let that retry run."""
    made = client.restore_credentials.await_count
    for wait in _WAITS:
        async_fire_time_changed(hass, dt_util.utcnow() + wait)
        await hass.async_block_till_done()
        if client.restore_credentials.await_count > made:
            return wait
    pytest.fail(f"no retry within {_WAITS[-1]}")


@pytest.mark.regression
async def test_a_transient_setup_failure_loads_the_entry_and_shows_a_repair(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """Setup raised ConfigEntryNotReady, so HA retried it every 5…600 s indefinitely."""
    entry = await _setup(
        hass, patched_client, make_cloud_client(_outage()), unload_after
    )

    assert entry.state is ConfigEntryState.LOADED
    issue = login_issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "cloud_login_retrying"
    assert issue.translation_placeholders == {
        "account": ACCOUNT,
        "error": "oauth2/token answered HTTP 503",
    }


async def test_the_retry_restores_the_cache_and_never_logs_in_with_the_password(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """The retry may only spend the cached refresh token, never a password grant."""
    client = make_cloud_client(_outage(), _outage())
    await _setup(hass, patched_client, client, unload_after)

    await _advance(hass)

    assert client.restore_credentials.await_count == 2
    client.login_and_initiate_cloud.assert_not_awaited()


async def test_no_retry_runs_before_the_interval(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """Retrying sooner would load the cloud during exactly the outage it reported."""
    client = make_cloud_client(_outage(), _outage())
    await _setup(hass, patched_client, client, unload_after)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=14))
    await hass.async_block_till_done()

    assert client.restore_credentials.await_count == 1


@pytest.mark.regression
async def test_an_outage_is_retried_at_growing_intervals_and_never_given_up(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """The retries stopped after 75 minutes, leaving a longer outage to a manual reload."""
    client = make_cloud_client(*(_outage() for _ in range(60)))
    entry = await _setup(hass, patched_client, client, unload_after)

    waits = [await _wait_for_retry(hass, client) for _ in range(50)]

    hours = [wait / timedelta(hours=1) for wait in waits]
    assert hours[:8] == [0.25, 0.5, 1, 2, 4, 8, 12, 12]
    assert set(hours[8:]) == {12}, "a long outage must not end the retries"
    issue = login_issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "cloud_login_retrying"
    assert reauth_flows(hass) == [], "signing in again does not end an outage"


async def test_a_successful_retry_reloads_the_entry_to_bring_the_cloud_up(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """The cloud devices' coordinators and entities are built only by setup."""
    client = make_cloud_client(_outage(), None, None)
    entry = await _setup(hass, patched_client, client, unload_after)

    await _advance(hass)

    # setup, the retry, and the setup the reload ran
    assert client.restore_credentials.await_count == 3
    assert entry.state is ConfigEntryState.LOADED
    assert login_issue(hass, entry) is None
    client.login_and_initiate_cloud.assert_not_awaited()


async def test_a_rejection_on_retry_stops_retrying_and_asks_for_reauthentication(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """A rejected refresh token does not become valid by waiting."""
    client = make_cloud_client()
    outcomes = iter([_outage(), _rejected(), _outage()])

    async def _restore(*_args: Any, **_kwargs: Any) -> None:
        exc = next(outcomes)
        if isinstance(exc, ReLoginRequiredError):
            client.reauth_required = "refresh token rejected"
        raise exc

    client.restore_credentials.side_effect = _restore
    entry = await _setup(hass, patched_client, client, unload_after)

    await _advance(hass, periods=3)

    assert client.restore_credentials.await_count == 2
    assert len(reauth_flows(hass)) == 1
    assert CONF_AEP_DATA not in entry.data
    assert login_issue(hass, entry) is None


async def test_an_unrecoverable_auth_error_cancels_the_pending_retry(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """Once the library has declared the login dead, no retry may spend the cache."""
    client = make_cloud_client(_outage(), _outage())
    entry = await _setup(hass, patched_client, client, unload_after)

    await client.on_unrecoverable_auth_error(
        ACCOUNT, TransportType.CLOUD_MAMMOTION, _rejected()
    )
    await hass.async_block_till_done()
    await _advance(hass, periods=2)

    assert client.restore_credentials.await_count == 1
    assert len(reauth_flows(hass)) == 1
    assert login_issue(hass, entry) is None


async def test_an_unrecoverable_auth_error_clears_the_cache_this_client_restored(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """A restart before reauth must not re-spend the dead tokens on setup."""
    client = make_cloud_client(None)
    entry = await _setup(hass, patched_client, client, unload_after)

    await client.on_unrecoverable_auth_error(
        ACCOUNT, TransportType.CLOUD_MAMMOTION, _rejected()
    )

    assert CONF_AEP_DATA not in entry.data


@pytest.mark.regression
async def test_an_old_clients_rejection_keeps_the_cache_a_flow_saved_since(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """The old session's rejection wiped the fresh login a reauth had just saved."""
    client = make_cloud_client(None)
    entry = await _setup(hass, patched_client, client, unload_after)
    fresh = {"token": "saved-by-flow"}
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_AEP_DATA: fresh}
    )

    await client.on_unrecoverable_auth_error(
        ACCOUNT, TransportType.CLOUD_MAMMOTION, _rejected()
    )

    assert entry.data[CONF_AEP_DATA] is fresh


@pytest.mark.regression
async def test_an_old_clients_rejection_does_not_prompt_after_a_flow_saved_a_login(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """The entry is reloading with the flow's fresh login, so a reauth prompt is spurious."""
    client = make_cloud_client(None)
    entry = await _setup(hass, patched_client, client, unload_after)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_AEP_DATA: {"token": "saved-by-flow"}}
    )

    await client.on_unrecoverable_auth_error(
        ACCOUNT, TransportType.CLOUD_MAMMOTION, _rejected()
    )
    await hass.async_block_till_done()

    assert reauth_flows(hass) == []


async def test_unloading_cancels_the_retry_and_clears_the_repair(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """A timer left behind would restore a session on a client that has been stopped."""
    client = make_cloud_client(_outage(), _outage())
    entry = await _setup(hass, patched_client, client, unload_after)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await _advance(hass, periods=2)

    assert client.restore_credentials.await_count == 1
    assert login_issue(hass, entry) is None


@pytest.mark.regression
async def test_an_unrecoverable_auth_error_starts_reauth_before_any_ble_connect(
    hass: HomeAssistant,
    patched_client: list[MagicMock],
    unload_after: list[MockConfigEntry],
) -> None:
    """The callback awaited each BLE connect first, so a hung or failing one cost the reauth."""
    client = make_cloud_client(None)
    handles = []
    for name in ("Luba-VS1", "Luba-VS2"):
        handle = create_autospec(DeviceHandle, instance=True)
        handle.device_name = name
        handle.has_transport.return_value = True
        handles.append(handle)
    client.device_registry.all_devices = handles
    never = asyncio.Event()

    async def _connect(device_name: str, *_args: Any) -> None:
        if device_name == "Luba-VS1":
            raise RuntimeError("proxy dropped the link")
        await never.wait()

    client.connect_ble.side_effect = _connect
    await _setup(hass, patched_client, client, unload_after)

    await asyncio.wait_for(
        client.on_unrecoverable_auth_error(
            ACCOUNT, TransportType.CLOUD_MAMMOTION, _rejected()
        ),
        timeout=_CALLBACK_TIMEOUT,
    )
    await asyncio.sleep(0)
    # Release the hung connect so no task outlives the test.
    never.set()
    await hass.async_block_till_done()

    assert len(reauth_flows(hass)) == 1
    assert [call.args[0] for call in client.connect_ble.await_args_list] == [
        "Luba-VS1",
        "Luba-VS2",
    ]
    for handle in handles:
        handle.set_prefer_ble.assert_called_once_with(value=True)
