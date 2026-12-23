"""Which mower, if any, camera platform setup asks the cloud for a stream token."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from pymammotion.data.model.device import Device
from pymammotion.http.model.http import Response
from user_command_support import make_cloud_report_coordinator

from custom_components.mammotion.camera import (
    MammotionWebRTCCamera,
    async_setup_entry,
)
from custom_components.mammotion.coordinator import (
    DEVICE_NOT_RESPONDING_CODE,
    MammotionReportUpdateCoordinator,
)
from custom_components.mammotion.models import MammotionMowerData

_FIRST = "Luba-VS1000001"
_SECOND = "Luba-VS1000002"


def make_camera_mower(name: str, *, reported_offline: bool) -> MammotionMowerData:
    """Build mower data over a real coordinator whose cloud refuses every token.

    The refusal ends the token path before it would reach Agora.
    """
    coordinator = make_cloud_report_coordinator(name, reported_offline=reported_offline)
    device = MagicMock(spec=Device, device_name=name, iot_id=f"iot-{name}")
    coordinator.device = device
    coordinator.ice_servers = []
    coordinator._stream_data = None
    coordinator._stream_data_fetched_at = 0.0
    coordinator._agora_response = None
    coordinator.manager.get_stream_subscription = AsyncMock(
        return_value=Response(code=DEVICE_NOT_RESPONDING_CODE, msg="offline")
    )
    return MagicMock(
        spec=MammotionMowerData, device=device, reporting_coordinator=coordinator
    )


async def _set_up(
    hass: HomeAssistant, *mowers: MammotionMowerData
) -> list[MammotionWebRTCCamera]:
    """Set the camera platform up for *mowers* and return the entities it adds."""
    added: list[MammotionWebRTCCamera] = []
    entry = SimpleNamespace(runtime_data=SimpleNamespace(mowers=list(mowers)))
    await async_setup_entry(hass, entry, added.extend)
    return added


def _token_requests(mower: MammotionMowerData) -> int:
    coordinator: MammotionReportUpdateCoordinator = mower.reporting_coordinator
    return coordinator.manager.get_stream_subscription.await_count


@pytest.mark.regression
async def test_setup_requests_no_token_when_the_cloud_reports_the_mower_offline(
    hass: HomeAssistant,
) -> None:
    """Setup asked for a token the cloud could only refuse, on every start.

    A mower switched off for the winter logged an error and three warnings
    (code 50504) each time Home Assistant started.  The cameras must still be
    created, so the live view works once the mower is back.
    """
    mower = make_camera_mower(_FIRST, reported_offline=True)

    added = await _set_up(hass, mower)

    assert _token_requests(mower) == 0
    assert [entity.entity_description.key for entity in added] == [
        "webrtc_camera",
        "webrtc_camera_right",
    ]


async def test_setup_requests_a_token_when_the_mower_is_online(
    hass: HomeAssistant,
) -> None:
    """The ICE servers still come from a token fetched at setup."""
    mower = make_camera_mower(_FIRST, reported_offline=False)

    await _set_up(hass, mower)

    assert _token_requests(mower) == 1


@pytest.mark.regression
async def test_setup_asks_an_online_mower_when_the_first_is_offline(
    hass: HomeAssistant,
) -> None:
    """Only the first mower was ever asked, so an offline one cost all of them.

    The ICE servers are shared by every mower on the account; any mower that is
    online can supply them.
    """
    offline = make_camera_mower(_FIRST, reported_offline=True)
    online = make_camera_mower(_SECOND, reported_offline=False)

    await _set_up(hass, offline, online)

    assert _token_requests(offline) == 0
    assert _token_requests(online) == 1
