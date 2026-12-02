"""Test the wireless sensor."""

import asyncio
import logging
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from vivintpy.devices import VivintDevice, get_device_class
from vivintpy.devices.alarm_panel import DEVICE_DISCOVERED, AlarmPanel
from vivintpy.devices.wireless_sensor import WirelessSensor
from vivintpy.enums import (
    ArmedState,
    DeviceType,
    EquipmentCode,
    EquipmentType,
    SensorType,
)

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


def test_reported_equipment_type_is_used() -> None:
    """Test a reported "eqt" takes precedence over the equipment code."""
    sensor = WirelessSensor(security_sensor_data(eqt=EquipmentType.WATER.value))
    assert sensor.equipment_type == EquipmentType.WATER
