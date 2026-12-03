"""Module that implements the WirelessSensor class."""

from __future__ import annotations

import logging

from ..const import WirelessSensorAttribute as Attributes
from ..enums import DeviceType, EquipmentCode, EquipmentType, SensorChime, SensorType
from ..utils import first_or_none
from . import BypassTamperDevice, VivintDevice
from .alarm_panel import AlarmPanel

_LOGGER = logging.getLogger(__name__)

# Security sensors (Z-Wave Long Range) don't report an equipment type, so it is
# derived from their equipment code instead.
EQUIPMENT_TYPE_BY_CODE = {
    EquipmentCode.VS_ZWDW01_DOOR_WINDOW: EquipmentType.CONTACT,
    EquipmentCode.VS_ZWPIR01_MOTION: EquipmentType.MOTION,
}


class WirelessSensor(BypassTamperDevice, VivintDevice):
    """Represents a Vivint wireless sensor device."""

    alarm_panel: AlarmPanel

    def __init__(self, data: dict, alarm_panel: AlarmPanel | None = None) -> None:
        """Initialize a wireless sesnor."""
        # the last sound sent, until the panel reports a sound again
        self._sent_chime: int | None = None
        super().__init__(data=data, alarm_panel=alarm_panel)
        self.__update_parent()
        if (
            Attributes.EQUIPMENT_TYPE not in self.data
            and self.equipment_code not in EQUIPMENT_TYPE_BY_CODE
        ):
            _LOGGER.debug(
                "No equipment type for sensor %s with equipment code %s",
                self.id,
                self.data.get(Attributes.EQUIPMENT_CODE),
            )

    def __repr__(self) -> str:
        """Return custom __repr__ of wireless sensor."""
        return (
            f"<{self.__class__.__name__}|{self.equipment_type} {self.id}, {self.name}>"
        )

    @property
    def model(self) -> str:
        """Return the equipment_code as the model of this sensor."""
        return self.equipment_code.name

    @property
    def software_version(self) -> str | None:
        """Return the software version of this device, if any."""
        if (version := self.data.get(Attributes.SENSOR_FIRMWARE_VERSION)) is not None:
            return str(version)
        return None

    @property
    def equipment_code(self) -> EquipmentCode:
        """Return the equipment code of this sensor."""
        return EquipmentCode(self.data.get(Attributes.EQUIPMENT_CODE))  # type: ignore

    @property
    def equipment_type(self) -> EquipmentType:
        """Return the equipment type of this sensor."""
        if (equipment_type := self.data.get(Attributes.EQUIPMENT_TYPE)) is None:
            return EQUIPMENT_TYPE_BY_CODE.get(
                self.equipment_code, EquipmentType.UNKNOWN
            )
        return EquipmentType(equipment_type)

    @property
    def sensor_type(self) -> SensorType:
        """Return the sensor type of this sensor."""
        return SensorType(self.data.get(Attributes.SENSOR_TYPE))  # type: ignore

    @property
    def is_on(self) -> bool:
        """Return `True` if the sensor's state is on."""
        return bool(self.data.get(Attributes.STATE))

    @property
    def chime_enabled(self) -> bool | None:
        """Return `True` if the sensor chimes when it opens, or `None` if unknown."""
        if (enabled := self.data.get(Attributes.CHIME_ENABLED)) is None:
            return None
        return bool(enabled)

    @property
    def chime(self) -> SensorChime | None:
        """
        Return the sound the sensor chimes with, or `None` if unknown.

        The sound is kept while the chime is off, so it's what turning it on uses.
        """
        if (chime := self.data.get(Attributes.CHIME)) is None:
            return None
        return SensorChime(chime)

    async def set_chime(self, chime: SensorChime | int | None) -> None:
        """
        Set the sound the sensor chimes with, which turns the chime on.

        `None` turns the chime off instead, keeping its sound.
        """
        if chime is not None and int(chime) < 1:
            raise ValueError(f"{chime!r} is not a sound the sensor can chime with")
        await self.api.set_sensor_chime(
            self.alarm_panel.id, self.id, None if chime is None else int(chime)
        )
        if chime is not None:
            self._sent_chime = int(chime)

    async def enable_chime(self) -> None:
        """Turn the chime on, with its last sound or the traditional doorbell."""
        chime: SensorChime | int | None = self._sent_chime or self.chime
        if chime in (None, SensorChime.UNKNOWN):
            chime = SensorChime.TRADITIONAL_DOORBELL
        await self.set_chime(chime)

    async def disable_chime(self) -> None:
        """Turn the chime off, keeping its sound."""
        await self.set_chime(None)

    @property
    def is_valid(self) -> bool:
        """Return `True` if the wireless sensor is valid."""
        return (
            # Security sensors (Z-Wave Long Range) don't have a serial number
            (
                self.serial_number is not None
                or self.device_type == DeviceType.SECURITY_SENSOR
            )
            and self.equipment_code != EquipmentCode.OTHER
            and self.sensor_type != SensorType.UNUSED
        )

    def update_data(self, new_val: dict, override: bool = False) -> None:
        """Update entity's raw data."""
        super().update_data(new_val=new_val, override=override)
        if Attributes.CHIME in new_val:
            self._sent_chime = None
        self.__update_parent()

    def __update_parent(self) -> None:
        if (
            self.data.get(Attributes.HIDDEN)
            and self._parent is None
            and (serial_number := self.serial_number) is not None
        ):
            self._parent = first_or_none(
                self.alarm_panel.devices,
                lambda parent: (
                    parent is not self and parent.serial_number == serial_number
                ),
            )

    async def set_bypass(self, bypass: bool) -> None:
        """Bypass/unbypass the sensor."""
        await self.api.set_sensor_state(
            self.alarm_panel.id, self.alarm_panel.partition_id, self.id, bypass
        )

    async def bypass(self) -> None:
        """Bypass the sensor."""
        await self.set_bypass(True)

    async def unbypass(self) -> None:
        """Unbypass the sensor."""
        await self.set_bypass(False)
