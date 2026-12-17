"""A diagnostics download has to carry every device on the entry.

A pool cleaner was simply absent: ``async_get_config_entry_diagnostics`` walked
``runtime_data.mowers`` and ``runtime_data.RTK`` and never ``.spino``, so the
one kind of device with its own coordinator and its own state model was the one
missing from the dump people attach to bug reports.
"""

import json
from dataclasses import dataclass
from unittest.mock import MagicMock

import pytest
from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant
from pymammotion.data.model.device import (
    MowingDevice,
    PoolCleanerDevice,
    RTKBaseStationDevice,
)
from pymammotion.data.model.hash_list import Plan
from pymammotion.data.model.pool_state import PoolPlan
from pymammotion.data.mqtt.properties import ThingPropertiesMessage

from custom_components.mammotion.diagnostics import (
    async_get_config_entry_diagnostics,
)

_MOWER = "Luba-VS563L6H"
_RTK = "RTKBAU242721575"
_SPINO = "Spino-E1C36JT4"


@dataclass
class _Runtime:
    """Stands in for MammotionDevices; diagnostics reads these three lists."""

    mowers: list
    RTK: list
    spino: list


def _record(name: str, data: object, *, reporting: bool) -> MagicMock:
    """One entry in a runtime_data list, with the account record it carries."""
    record = MagicMock()
    record.name = name
    coordinator = MagicMock()
    coordinator.data = data
    if reporting:
        record.reporting_coordinator = coordinator
    else:
        record.coordinator = coordinator
    record.device.to_dict.return_value = {"device_name": name, "iot_id": f"iot-{name}"}
    return record


def _entry() -> MagicMock:
    entry = MagicMock()
    entry.runtime_data = _Runtime(
        mowers=[_record(_MOWER, MowingDevice(name=_MOWER), reporting=True)],
        RTK=[_record(_RTK, RTKBaseStationDevice(name=_RTK), reporting=False)],
        spino=[_record(_SPINO, PoolCleanerDevice(name=_SPINO), reporting=False)],
    )
    return entry


async def test_every_device_kind_is_in_the_dump(hass: HomeAssistant) -> None:
    """The reported gap: the Spino was missing from diagnostics."""
    result = await async_get_config_entry_diagnostics(hass, _entry())

    assert set(result) == {_MOWER, _RTK, _SPINO}


async def test_the_pool_cleaner_state_is_serialised(hass: HomeAssistant) -> None:
    """Its own state model has to come through, not just the name."""
    result = await async_get_config_entry_diagnostics(hass, _entry())

    spino = result[_SPINO]
    assert spino["name"] == _SPINO
    # Fields a MowingDevice does not have, so a mower dump could not pass this.
    assert {"pool_state", "pool_map", "bt_mac", "wifi_ssid"} <= set(spino)


async def test_each_device_carries_its_account_record(hass: HomeAssistant) -> None:
    """``device`` is the Aliyun binding, and it is per device, not shared."""
    result = await async_get_config_entry_diagnostics(hass, _entry())

    for name in (_MOWER, _RTK, _SPINO):
        assert result[name]["device"]["device_name"] == name


async def test_an_entry_with_no_pool_cleaner_is_unaffected(
    hass: HomeAssistant,
) -> None:
    """The common case must not start emitting an empty key."""
    entry = _entry()
    entry.runtime_data.spino = []

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert set(result) == {_MOWER, _RTK}


async def test_network_identifiers_are_redacted(hass: HomeAssistant) -> None:
    """A dump goes into a public issue; the household's network must not."""
    spino = PoolCleanerDevice(name=_SPINO)
    spino.bt_mac = "34:b7:da:6f:7f:ee"
    spino.wifi_mac = "34:b7:da:6f:7f:ec"
    spino.wifi_ssid = "IOT"
    spino.ip = "192.168.20.191"
    entry = _entry()
    entry.runtime_data.spino = [_record(_SPINO, spino, reporting=False)]

    result = await async_get_config_entry_diagnostics(hass, entry)

    dumped = result[_SPINO]
    for key in ("bt_mac", "wifi_mac", "wifi_ssid", "ip"):
        assert dumped[key] == REDACTED, key
    assert "192.168.20.191" not in str(result)
    assert "34:b7:da:6f:7f:ee" not in str(result)


async def test_the_sim_and_modem_identifiers_are_redacted(hass: HomeAssistant) -> None:
    """A 4G mower's IMEI, IMSI and ICCID identify the modem and the SIM, not the fault."""
    mower = MowingDevice(name=_MOWER)
    mnet = mower.report_data.dev.mnet_info
    mnet.model, mnet.imei, mnet.imsi, mnet.iccid = (
        "EC200A",
        "863819075685874",
        "232010867745532",
        "89430103525300305328",
    )
    mnet.sim, mnet.link_type, mnet.rssi, mnet.operator = (
        "SIM_OK",
        "MNET_LINK_4G",
        -67,
        "24008",
    )
    entry = _entry()
    entry.runtime_data.mowers = [_record(_MOWER, mower, reporting=True)]

    result = await async_get_config_entry_diagnostics(hass, entry)

    dumped = result[_MOWER]["report_data"]["dev"]["mnet_info"]
    for key in ("imei", "imsi", "iccid"):
        assert dumped[key] == REDACTED, key
    assert (
        dumped["model"],
        dumped["sim"],
        dumped["link_type"],
        dumped["rssi"],
        dumped["operator"],
    ) == ("EC200A", "SIM_OK", "MNET_LINK_4G", -67, "24008")
    for secret in ("863819075685874", "232010867745532", "89430103525300305328"):
        assert secret not in str(result)


@pytest.mark.regression
async def test_the_garden_position_is_redacted(hass: HomeAssistant) -> None:
    """A public dump gave away where the garden is.

    lat/lon (the RTK base station's) and latitude/longitude (the mower's own)
    were kept on purpose and went into issues as-is.
    """
    rtk = RTKBaseStationDevice(name=_RTK)
    rtk.lat, rtk.lon = -0.674905, 3.059871
    mower = MowingDevice(name=_MOWER)
    mower.location.device.latitude = -0.674911
    mower.location.device.longitude = 3.059877
    entry = _entry()
    entry.runtime_data.RTK = [_record(_RTK, rtk, reporting=False)]
    entry.runtime_data.mowers = [_record(_MOWER, mower, reporting=True)]

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert (result[_RTK]["lat"], result[_RTK]["lon"]) == (REDACTED, REDACTED)
    position = result[_MOWER]["location"]["device"]
    assert (position["latitude"], position["longitude"]) == (REDACTED, REDACTED)
    for secret in ("-0.6749", "3.0598"):
        assert secret not in str(result), secret


@pytest.mark.regression
async def test_the_map_geometry_is_redacted(hass: HomeAssistant) -> None:
    """The map's GeoJSON carries the garden outline in longitude/latitude and went out as-is."""
    mower = MowingDevice(name=_MOWER)
    garden = {"type": "Polygon", "coordinates": [[[174.712345, -36.812345]]]}
    mower.map.generated_geojson = {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": garden, "properties": {}}],
    }
    entry = _entry()
    entry.runtime_data.mowers = [_record(_MOWER, mower, reporting=True)]

    result = await async_get_config_entry_diagnostics(hass, entry)

    feature = result[_MOWER]["map"]["generated_geojson"]["features"][0]
    assert feature["geometry"] == {"type": "Polygon", "coordinates": REDACTED}
    for secret in ("174.712", "-36.812"):
        assert secret not in str(result), secret


@pytest.mark.regression
async def test_the_cloud_account_identity_is_redacted(hass: HomeAssistant) -> None:
    """The account identities, a shared device's sharer and receiver included, went out as-is."""
    entry = _entry()
    identities = {
        "identity_id": "50b3ca9e5fd94f8a",
        "identity_alias": "owner@example.com",
        "initiator_identity_id": "7c21de0a9b3f4e15",
        "initiator_alias": "sharer@example.com",
        "receiver_identity_id": "e94f02b7c6a84d39",
        "receiver_alias": "receiver@example.com",
    }
    entry.runtime_data.mowers[0].device.to_dict.return_value = {
        "device_name": _MOWER,
        **identities,
    }

    result = await async_get_config_entry_diagnostics(hass, entry)

    account = result[_MOWER]["device"]
    assert {key: account[key] for key in identities} == dict.fromkeys(
        identities, REDACTED
    )
    for secret in identities.values():
        assert secret not in str(result), secret


@pytest.mark.regression
async def test_the_account_user_id_in_stored_schedules_is_redacted(
    hass: HomeAssistant,
) -> None:
    """A mower's Plan (user_id) and a Spino's PoolPlan (userid) carry the account and went out as-is."""
    mower = MowingDevice(name=_MOWER)
    mower.map.plan["1"] = Plan(plan_id="1", user_id="a1b2c3d4e5f60718")
    spino = PoolCleanerDevice(name=_SPINO)
    spino.plans[1] = PoolPlan(userid="0918f7e6d5c4b3a2")
    entry = _entry()
    entry.runtime_data.mowers = [_record(_MOWER, mower, reporting=True)]
    entry.runtime_data.spino = [_record(_SPINO, spino, reporting=False)]

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result[_MOWER]["map"]["plan"]["1"]["user_id"] == REDACTED
    assert result[_SPINO]["plans"][1]["userid"] == REDACTED
    assert result[_MOWER]["map"]["plan"]["1"]["plan_id"] == "1"
    for secret in ("a1b2c3d4e5f60718", "0918f7e6d5c4b3a2"):
        assert secret not in str(result), secret


async def test_what_makes_a_dump_readable_survives(hass: HomeAssistant) -> None:
    """Redaction has to stop short of what ties a dump's devices and map areas together."""
    mower = MowingDevice(name=_MOWER)
    mower.map.generated_geojson = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "geometry": {}, "properties": {"title": "area 1"}}
        ],
    }
    entry = _entry()
    entry.runtime_data.mowers = [_record(_MOWER, mower, reporting=True)]

    result = await async_get_config_entry_diagnostics(hass, entry)

    feature = result[_MOWER]["map"]["generated_geojson"]["features"][0]
    assert feature["properties"] == {"title": "area 1"}
    for name in (_MOWER, _RTK, _SPINO):
        assert result[name]["device"]["iot_id"] == f"iot-{name}"


# The identifying part of ``networkInfo`` from pymammotion's Yuka fixture, plus the
# 4G fields a cellular unit adds.
_NETWORK_INFO = {
    "ssid": "TestNet",
    "ip": "192.168.1.100",
    "wifi_sta_mac": "02:00:00:12:34:56",
    "wifi_rssi": -62,
    "bt_mac": "02:00:00:12:34:57",
    "imei": "863819075685874",
    "imsi": "232010867745532",
    "iccid": "89430103525300305328",
    "mnet_ip": "10.64.12.7",
    "used_net": 1,
}


def _properties(items: dict) -> ThingPropertiesMessage:
    """Build a ``thing.properties`` envelope as pymammotion stores it on the device."""
    params = dict.fromkeys(
        (
            "_tenant_id",
            "group_id",
            "batch_id",
            "_trace_id",
            "request_id",
            "_category_key",
            "namespace",
            "tenant_id",
        ),
        "",
    )
    params |= {
        "device_type": "LawnMower",
        "category_key": "LawnMower",
        "check_failed_data": {},
        "group_id_list": [],
        "gmt_create": 0,
        "generate_time": 0,
        "product_key": "a1biqVGvxrE",
        "device_name": _MOWER,
        "iot_id": f"iot-{_MOWER}",
        "jmsx_delivery_count": 1,
        "check_level": 0,
        "qos": 1,
        "thing_type": "DEVICE",
        "tenant_instance_id": "",
        "items": items,
    }
    return ThingPropertiesMessage.from_dict(
        {"method": "thing.properties", "id": "1", "version": "1.0", "params": params}
    )


def _entry_with_properties(items: dict) -> MagicMock:
    mower = MowingDevice(name=_MOWER)
    mower.mqtt_properties = _properties(items)
    entry = _entry()
    entry.runtime_data.mowers = [_record(_MOWER, mower, reporting=True)]
    return entry


@pytest.mark.regression
async def test_network_info_inside_the_properties_envelope_is_redacted(
    hass: HomeAssistant,
) -> None:
    """``networkInfo.value`` is a JSON string, so the redactor never saw the keys in it (#921).

    The raw ``thing.properties`` envelope went into the dump as-is, carrying the
    household's SSID, IP and MACs (and a 4G unit's SIM identifiers) in plain text.
    """
    entry = _entry_with_properties(
        {"networkInfo": {"time": 1, "value": json.dumps(_NETWORK_INFO)}}
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    network = result[_MOWER]["mqtt_properties"]["params"]["items"]["networkInfo"][
        "value"
    ]
    for key in (
        "ssid",
        "ip",
        "wifi_sta_mac",
        "bt_mac",
        "imei",
        "imsi",
        "iccid",
        "mnet_ip",
    ):
        assert network[key] == REDACTED, key
        assert str(_NETWORK_INFO[key]) not in str(result), key
    # What the blob is read for (signal, which link is in use) survives.
    assert (network["wifi_rssi"], network["used_net"]) == (-62, 1)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("18561", id="a-version-number"),
        pytest.param("{not json", id="looks-like-an-object"),
        pytest.param("", id="empty"),
    ],
)
async def test_a_string_that_is_not_a_json_structure_is_left_as_is(
    hass: HomeAssistant, value: str
) -> None:
    """Only a JSON object or list is unpacked; a scalar string stays the string it was."""
    entry = _entry_with_properties({"rtkVersion": {"time": 1, "value": value}})

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert (
        result[_MOWER]["mqtt_properties"]["params"]["items"]["rtkVersion"]["value"]
        == value
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(
            json.dumps([json.dumps(_NETWORK_INFO)]), id="json-strings-in-a-json-list"
        ),
        pytest.param(
            json.dumps({"info": json.dumps(_NETWORK_INFO)}), id="json-inside-json"
        ),
    ],
)
async def test_identifiers_in_any_json_structure_string_are_redacted(
    hass: HomeAssistant, value: str
) -> None:
    """A list, or a JSON string nested in one, must not carry an identifier past the redactor."""
    entry = _entry_with_properties({"deviceOtherInfo": {"time": 1, "value": value}})

    result = await async_get_config_entry_diagnostics(hass, entry)

    for key in (
        "ssid",
        "ip",
        "wifi_sta_mac",
        "bt_mac",
        "imei",
        "imsi",
        "iccid",
        "mnet_ip",
    ):
        assert str(_NETWORK_INFO[key]) not in str(result), key
    assert REDACTED in str(
        result[_MOWER]["mqtt_properties"]["params"]["items"]["deviceOtherInfo"]
    )
