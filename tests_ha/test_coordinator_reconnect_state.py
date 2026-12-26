"""The report that ends an offline spell is what Home Assistant goes on showing."""

import pytest
from area_rename_support import make_area_rename_rig
from homeassistant.core import HomeAssistant
from pymammotion.data.model.device import MowingDevice
from pymammotion.proto import (
    LubaMsg,
    MctlSys,
    MsgCmdType,
    MsgDevice,
    ReportInfoData,
    RptDevStatus,
)
from pymammotion.transport.base import TransportAvailability, TransportType
from pymammotion.utility.constant.device_constant import WorkMode

_REPORT = bytes(
    LubaMsg(
        msgtype=MsgCmdType.EMBED_SYS,
        sender=MsgDevice.DEV_MAINCTL,
        rcver=MsgDevice.DEV_MOBILEAPP,
        sys=MctlSys(
            toapp_report_data=ReportInfoData(
                dev=RptDevStatus(sys_status=WorkMode.MODE_WORKING, battery_val=64)
            )
        ),
    )
)


@pytest.mark.regression
async def test_the_report_that_brings_the_mower_back_is_kept(
    hass: HomeAssistant,
) -> None:
    """The state from before the report used to replace it until the next poll.

    The first cloud frame also clears the offline flag, and the library pushes that
    change from a task that runs after the report's own push, with the older state.
    """
    rig = await make_area_rename_rig(hass, MowingDevice())
    rig.handle.update_availability(
        TransportType.CLOUD_ALIYUN,
        TransportAvailability.CONNECTED,
        mqtt_reported_offline=True,
    )
    await hass.async_block_till_done()

    await rig.handle.on_raw_message(_REPORT, TransportType.CLOUD_ALIYUN)
    await hass.async_block_till_done()

    dev = rig.coordinator.data.report_data.dev
    assert (dev.sys_status, dev.battery_val) == (WorkMode.MODE_WORKING, 64)
    await rig.coordinator.async_shutdown()
