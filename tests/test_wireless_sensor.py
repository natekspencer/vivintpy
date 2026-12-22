"""Test the wireless sensor."""

import asyncio
import json
import logging
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientResponseError

from vivintpy.api import VivintSkyApi
from vivintpy.devices import VivintDevice, get_device_class
from vivintpy.devices.alarm_panel import DEVICE_DISCOVERED, AlarmPanel
from vivintpy.devices.wireless_sensor import WirelessSensor
from vivintpy.enums import (
    ArmedState,
    DeviceType,
    EquipmentCode,
    EquipmentType,
    SensorChime,
    SensorType,
)
from vivintpy.exceptions import VivintSkyApiError
from vivintpy.system import System

from .test_alarm_panel import create_system


def security_sensor_data(**kwargs: Any) -> dict[str, Any]:
    """Return the data of a Z-Wave Long Range security sensor, which has no "eqt"."""
    return {
        "_id": 30,
        "t": "security_sensor_device",
        "n": "Front Door",
        "device_type_description": "Sensor alarm",
        "sku": "VS-ZWDW01-001",
        "is_zwave_long_range": True,
        "ec": 4001,
        "set": 1,
        "s": False,
        "b": 0,
        "ta": False,
        "bl": 97,
        "lb": False,
        "ol": True,
        **kwargs,
    }


def test_security_sensor_is_a_wireless_sensor() -> None:
    """Test a security sensor device is a wireless sensor."""
    assert get_device_class(DeviceType.SECURITY_SENSOR.value) == WirelessSensor


@pytest.mark.parametrize(
    ("code", "sensor_type", "equipment_code", "equipment_type"),
    [
        (4001, 1, EquipmentCode.VS_ZWDW01_DOOR_WINDOW, EquipmentType.CONTACT),
        (4021, 4, EquipmentCode.VS_ZWPIR01_MOTION, EquipmentType.MOTION),
    ],
)
def test_security_sensor_equipment(
    code: int,
    sensor_type: int,
    equipment_code: EquipmentCode,
    equipment_type: EquipmentType,
) -> None:
    """Test the equipment type of a security sensor comes from its code."""
    sensor = WirelessSensor(security_sensor_data(ec=code, set=sensor_type))

    assert sensor.equipment_code == equipment_code
    assert sensor.equipment_type == equipment_type
    assert sensor.sensor_type == SensorType(sensor_type)
    assert sensor.model == equipment_code.name


def test_security_sensor_state() -> None:
    """Test the state, bypass and tamper of a security sensor."""
    sensor = WirelessSensor(security_sensor_data())

    def state() -> tuple[bool, bool, bool]:
        return sensor.is_on, sensor.is_bypassed, sensor.is_tampered

    assert state() == (False, False, False)

    sensor.update_data({"s": True, "b": 1, "ta": True})
    assert state() == (True, True, True)


def test_unknown_equipment_type_without_eqt(caplog: pytest.LogCaptureFixture) -> None:
    """Test a sensor with no "eqt" and an unmapped code has an unknown type."""
    with caplog.at_level(logging.DEBUG, logger="vivintpy.devices.wireless_sensor"):
        sensor = WirelessSensor(security_sensor_data(ec=99999))

    assert sensor.equipment_type == EquipmentType.UNKNOWN
    assert "No equipment type for sensor 30 with equipment code 99999" in caplog.text


def test_mapped_equipment_code_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Test a sensor whose equipment type comes from its code isn't logged."""
    with caplog.at_level(logging.DEBUG, logger="vivintpy.devices.wireless_sensor"):
        WirelessSensor(security_sensor_data())

    assert "No equipment type" not in caplog.text


def panel_with(*devices: VivintDevice) -> AlarmPanel:
    """Return an alarm panel with the given devices."""
    panel = MagicMock(spec=AlarmPanel)
    panel.devices = list(devices)
    return cast(AlarmPanel, panel)


def test_hidden_sensor_without_serial_has_no_parent() -> None:
    """Test a hidden sensor with no serial doesn't match other serial-less devices."""
    other = WirelessSensor(security_sensor_data(_id=31))
    panel = panel_with(other)

    sensor = WirelessSensor(security_sensor_data(hidden=True), panel)
    panel.devices.append(sensor)
    sensor.update_data({"s": True})

    assert sensor.parent is None
    assert not sensor.is_subdevice


def test_hidden_sensor_parent_by_serial() -> None:
    """Test a hidden sensor's parent is the other device with its serial."""
    parent = VivintDevice({"_id": 31, "ser": 1234})
    panel = panel_with(VivintDevice({"_id": 32}))

    sensor = WirelessSensor(security_sensor_data(hidden=True, ser=1234), panel)
    panel.devices.append(sensor)
    sensor.update_data({"s": True})
    assert sensor.parent is None

    panel.devices.append(parent)
    sensor.update_data({"s": False})
    assert sensor.parent is parent


@pytest.mark.parametrize(
    ("data", "is_valid"),
    [
        (security_sensor_data(), True),
        (security_sensor_data(ec=EquipmentCode.OTHER.value), False),
        (security_sensor_data(set=SensorType.UNUSED.value), False),
        (security_sensor_data(t=DeviceType.WIRELESS_SENSOR.value), False),
        (security_sensor_data(t=DeviceType.WIRELESS_SENSOR.value, ser=1234), True),
    ],
)
def test_is_valid(data: dict[str, Any], is_valid: bool) -> None:
    """Test only security sensors are valid without a serial number."""
    assert WirelessSensor(data).is_valid is is_valid


async def test_new_security_sensor_is_discovered() -> None:
    """Test a newly added security sensor is discovered, despite having no serial."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    device_data = security_sensor_data(panid=panel.id)
    partition = {"panid": panel.id, "parid": panel.partition_id, "d": [device_data]}
    cast(MagicMock, system.api).get_device_data = AsyncMock(
        return_value={"system": {"par": [partition]}}
    )
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)

    panel.refresh(partition, new_device=True)
    await asyncio.wait_for(panel.handle_new_device(device_data["_id"]), timeout=5)

    discovered.assert_called_once()
    assert isinstance(discovered.call_args.args[0]["device"], WirelessSensor)

    panel.handle_pubnub_message({"op": "c", "da": {"d": [device_data]}})
    await asyncio.sleep(0.05)
    discovered.assert_called_once()


async def test_created_sensor_is_announced_once() -> None:
    """Test a sensor the panel reports as created twice is announced only once."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    device_data = security_sensor_data(panid=panel.id)
    partition = {"panid": panel.id, "parid": panel.partition_id, "d": [device_data]}
    cast(MagicMock, system.api).get_device_data = AsyncMock(
        return_value={"system": {"par": [partition]}}
    )
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)
    message = {"op": "c", "da": {"d": [device_data]}}

    panel.handle_pubnub_message({"op": "c", "da": {"d": [device_data, device_data]}})
    await asyncio.sleep(0)
    panel.handle_pubnub_message(message)
    await asyncio.sleep(0)
    for _ in range(50):
        if discovered.called:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    discovered.assert_called_once()
    assert [device.id for device in panel.devices] == [device_data["_id"]]
    assert [raw["_id"] for raw in panel.data["d"]] == [device_data["_id"]]


async def test_created_sensors_in_one_message_are_each_announced() -> None:
    """Test every sensor in one create message is announced."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    devices_data = [
        security_sensor_data(_id=30, panid=panel.id),
        security_sensor_data(_id=31, n="Back Door", panid=panel.id),
    ]

    async def get_device_data(panel_id: int, device_id: int) -> dict:
        data = next(data for data in devices_data if data["_id"] == device_id)
        partition = {"panid": panel_id, "parid": panel.partition_id, "d": [data]}
        return {"system": {"par": [partition]}}

    cast(MagicMock, system.api).get_device_data = get_device_data
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)

    panel.handle_pubnub_message({"op": "c", "da": {"d": devices_data}})
    for _ in range(50):
        if discovered.call_count == 2:
            break
        await asyncio.sleep(0.01)

    assert sorted(call.args[0]["device"].id for call in discovered.call_args_list) == [
        30,
        31,
    ]
    assert sorted(raw["_id"] for raw in panel.data["d"]) == [30, 31]


async def test_created_sensor_is_announced_after_a_failed_fetch() -> None:
    """Test a sensor whose data couldn't be fetched is announced on its next create."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    device_data = security_sensor_data(panid=panel.id)
    partition = {"panid": panel.id, "parid": panel.partition_id, "d": [device_data]}
    cast(MagicMock, system.api).get_device_data = AsyncMock(
        side_effect=[VivintSkyApiError, {"system": {"par": [partition]}}]
    )
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)
    message = {"op": "c", "da": {"d": [device_data]}}

    panel.handle_pubnub_message(message)
    for _ in range(50):
        if device_data["_id"] in panel._undiscovered_ids:
            break
        await asyncio.sleep(0.01)
    discovered.assert_not_called()

    panel.handle_pubnub_message(message)
    for _ in range(50):
        if discovered.called:
            break
        await asyncio.sleep(0.01)

    discovered.assert_called_once()
    assert not panel._undiscovered_ids


async def test_failed_fetch_of_a_deleted_sensor_does_not_mark_its_replacement() -> None:
    """Test a failed fetch for a deleted sensor leaves a replacement with its id alone."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    device_data = security_sensor_data(panid=panel.id)
    partition = {"panid": panel.id, "parid": panel.partition_id, "d": [device_data]}
    fetch = asyncio.Event()
    calls = 0

    async def get_device_data(panel_id: int, device_id: int) -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            await fetch.wait()
            raise VivintSkyApiError
        return {"system": {"par": [partition]}}

    cast(MagicMock, system.api).get_device_data = get_device_data
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)
    panel.refresh({"d": [device_data]}, new_device=True)
    lookup = asyncio.create_task(panel.handle_new_device(device_data["_id"]))
    await asyncio.sleep(0)

    panel.handle_pubnub_message({"op": "d", "da": {"d": [device_data]}})
    panel.unregistered_devices.clear()
    panel.handle_pubnub_message({"op": "c", "da": {"d": [device_data]}})
    for _ in range(50):
        if discovered.called:
            break
        await asyncio.sleep(0.01)
    fetch.set()
    await asyncio.wait_for(lookup, timeout=5)

    discovered.assert_called_once()
    assert discovered.call_args.args[0]["device"] is panel.devices[0]
    assert not panel._undiscovered_ids


async def test_sensor_a_refresh_found_first_is_announced_on_its_create() -> None:
    """Test a sensor a refresh found before its create message is announced."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    device_data = security_sensor_data(panid=panel.id)
    partition = {"panid": panel.id, "parid": panel.partition_id, "d": [device_data]}
    cast(MagicMock, system.api).get_device_data = AsyncMock(
        return_value={"system": {"par": [partition]}}
    )
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)

    panel.refresh({**panel.data, "d": [device_data]})
    panel.handle_pubnub_message({"op": "c", "da": {"d": [device_data]}})
    for _ in range(50):
        if discovered.called:
            break
        await asyncio.sleep(0.01)

    discovered.assert_called_once()
    assert not panel._undiscovered_ids


async def test_created_sensor_is_announced_after_an_http_error() -> None:
    """Test a sensor whose fetch hit an HTTP error is announced on its next create."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    device_data = security_sensor_data(panid=panel.id)
    partition = {"panid": panel.id, "parid": panel.partition_id, "d": [device_data]}
    error = ClientResponseError(MagicMock(), (), status=500)
    cast(MagicMock, system.api).get_device_data = AsyncMock(
        side_effect=[error, {"system": {"par": [partition]}}]
    )
    discovered = MagicMock()
    panel.on(DEVICE_DISCOVERED, discovered)
    panel.refresh({"d": [device_data]}, new_device=True)
    panel._undiscovered_ids.clear()

    with pytest.raises(ClientResponseError):
        await panel.handle_new_device(device_data["_id"])
    panel.handle_pubnub_message({"op": "c", "da": {"d": [device_data]}})
    for _ in range(50):
        if discovered.called:
            break
        await asyncio.sleep(0.01)

    discovered.assert_called_once()


@pytest.mark.parametrize(
    "devices_data",
    [
        [{"t": "security_sensor_device", "ec": 4001, "set": 1}],
        [
            {"t": "security_sensor_device", "ec": 4001, "set": 1},
            security_sensor_data(),
        ],
    ],
)
async def test_created_device_without_an_id_is_ignored(
    devices_data: list[dict[str, Any]],
) -> None:
    """Test a device without an id in a create message is skipped."""
    system = create_system(ArmedState.DISARMED)
    panel = system.alarm_panels[0]
    cast(MagicMock, system.api).get_device_data = AsyncMock(
        side_effect=VivintSkyApiError
    )

    panel.handle_pubnub_message({"op": "c", "da": {"d": devices_data}})
    await asyncio.sleep(0)

    ids = [data["_id"] for data in devices_data if "_id" in data]
    assert [device.id for device in panel.devices] == ids
    assert [raw["_id"] for raw in panel.data["d"]] == ids


def test_reported_equipment_type_is_used() -> None:
    """Test a reported "eqt" takes precedence over the equipment code."""
    sensor = WirelessSensor(security_sensor_data(eqt=EquipmentType.WATER.value))
    assert sensor.equipment_type == EquipmentType.WATER


PANEL_ID = 1234567890123456
PARTITION_ID = 1
DEVICE_ID = 23


def create_sensor(**data: Any) -> tuple[WirelessSensor, MagicMock]:
    """Return a door sensor on a panel, with `data` added, and its mocked API."""
    api = MagicMock()
    api.set_sensor_chime = AsyncMock()
    system = System(
        {
            "system": {
                "panid": PANEL_ID,
                "u": [],
                "par": [
                    {
                        "panid": PANEL_ID,
                        "parid": PARTITION_ID,
                        "s": 1,
                        "d": [
                            {
                                "_id": DEVICE_ID,
                                "t": "wireless_sensor",
                                "n": "Front Door",
                                "ser": 111111,
                                "ec": 655,
                                "eqt": 1,
                                "set": 1,
                                **data,
                            }
                        ],
                    }
                ],
            }
        },
        api,
        name="Home",
        is_admin=True,
    )
    sensor = system.alarm_panels[0].devices[0]
    assert isinstance(sensor, WirelessSensor)
    return sensor, api


def test_chime() -> None:
    """The chime's state and sound come from the sensor's data."""
    sensor, _ = create_sensor(che=True, ch=5)
    assert sensor.chime_enabled is True
    assert sensor.chime is SensorChime.PIANO


def test_chime_off_keeps_sound() -> None:
    """Turning the chime off keeps the sound it had."""
    sensor, _ = create_sensor(che=True, ch=5)
    sensor.update_data({"che": False})
    assert sensor.chime_enabled is False
    assert sensor.chime is SensorChime.PIANO


def test_chime_unknown() -> None:
    """A sensor without chime data reports neither, and new sounds are unknown."""
    sensor, _ = create_sensor()
    assert sensor.chime_enabled is None
    assert sensor.chime is None

    sensor.update_data({"ch": 99})
    assert sensor.chime is SensorChime.UNKNOWN


async def test_set_chime() -> None:
    """Setting a sound sends it for the sensor on its panel."""
    sensor, api = create_sensor(che=False, ch=1)
    await sensor.set_chime(SensorChime.MELODY)
    api.set_sensor_chime.assert_awaited_once_with(PANEL_ID, DEVICE_ID, 8)


@pytest.mark.parametrize("chime", [SensorChime.UNKNOWN, 0])
async def test_set_chime_rejects_unknown(chime: int) -> None:
    """A sound the sensor can't chime with isn't sent."""
    sensor, api = create_sensor(che=True, ch=1)
    with pytest.raises(ValueError, match="not a sound"):
        await sensor.set_chime(chime)
    api.set_sensor_chime.assert_not_awaited()


async def test_enable_chime_uses_sound_just_set() -> None:
    """Turning the chime on uses a sound set before the panel reported it."""
    sensor, api = create_sensor(che=True, ch=1)
    await sensor.set_chime(SensorChime.MELODY)
    await sensor.disable_chime()
    api.set_sensor_chime.reset_mock()

    await sensor.enable_chime()
    api.set_sensor_chime.assert_awaited_once_with(PANEL_ID, DEVICE_ID, 8)


async def test_enable_chime_uses_sound_panel_reports_after() -> None:
    """A sound the panel reports after one was set is the one turning on uses."""
    sensor, api = create_sensor(che=True, ch=1)
    await sensor.set_chime(SensorChime.MELODY)
    sensor.update_data({"ch": SensorChime.PIANO.value, "che": False})
    api.set_sensor_chime.reset_mock()

    await sensor.enable_chime()
    api.set_sensor_chime.assert_awaited_once_with(PANEL_ID, DEVICE_ID, 5)


async def test_disable_chime() -> None:
    """Turning the chime off sends no sound."""
    sensor, api = create_sensor(che=True, ch=1)
    await sensor.disable_chime()
    api.set_sensor_chime.assert_awaited_once_with(PANEL_ID, DEVICE_ID, None)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"che": False, "ch": 11}, 11),
        ({"che": False}, 1),
        ({"che": False, "ch": 99}, 1),
    ],
)
async def test_enable_chime(data: dict, expected: int) -> None:
    """Turning the chime on keeps its sound, or uses the traditional doorbell."""
    sensor, api = create_sensor(**data)
    await sensor.enable_chime()
    api.set_sensor_chime.assert_awaited_once_with(PANEL_ID, DEVICE_ID, expected)


def create_api(status: int = 200) -> tuple[VivintSkyApi, MagicMock]:
    """Return an API with a valid session and the session's mocked put."""
    session = MagicMock()
    session.closed = False
    resp = MagicMock()
    resp.status = status
    resp.content_type = "application/json"
    resp.json = AsyncMock(return_value={})
    resp.raise_for_status = MagicMock()
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session.put = AsyncMock(return_value=resp)
    api = VivintSkyApi("user", refresh_token="refresh", client_session=session)
    api._VivintSkyApi__token = {"access_token": "access"}  # type: ignore[attr-defined]
    return api, session.put


@pytest.mark.parametrize(
    ("chime", "body"),
    [(3, {"chime": 3}), (None, {"chime_enabled": False})],
)
async def test_api_sets_sensor_chime(chime: int | None, body: dict) -> None:
    """The API puts the chime to the sensor API with the token."""
    api, put = create_api()
    with patch.object(api, "is_session_valid", return_value=True):
        await api.set_sensor_chime(PANEL_ID, DEVICE_ID, chime)

    put.assert_awaited_once()
    assert put.await_args.args[0] == (
        f"https://www.vivintsky.com/sensor-api/v2/system/{PANEL_ID}/sensors/{DEVICE_ID}"
    )
    assert json.loads(put.await_args.kwargs["data"]) == body
    assert put.await_args.kwargs["headers"]["Authorization"] == "Bearer access"


async def test_api_keeps_token_with_vivint() -> None:
    """A URL to another host goes under the API instead of getting the token."""
    api, put = create_api()
    with patch.object(api, "is_session_valid", return_value=True):
        await api._VivintSkyApi__put("https://example.com/x")  # type: ignore[attr-defined]
    assert (
        put.await_args.args[0] == "https://www.vivintsky.com/api/https://example.com/x"
    )


async def test_api_raises_when_chime_not_set() -> None:
    """The API raises when the sensor API doesn't accept the chime."""
    api, _ = create_api(status=204)
    with (
        patch.object(api, "is_session_valid", return_value=True),
        pytest.raises(VivintSkyApiError, match="Failed to set sensor chime"),
    ):
        await api.set_sensor_chime(PANEL_ID, DEVICE_ID, 3)
