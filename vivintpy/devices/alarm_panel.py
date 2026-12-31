"""Module that implements the AlarmPanel class."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import grpc

from ..api import VivintSkyApi
from ..const import AlarmPanelAttribute as Attribute
from ..const import (
    PanelUpdateAttribute,
    PubNubMessageAttribute,
    PubNubOperatorAttribute,
    SystemAttribute,
)
from ..entity import UPDATE
from ..enums import ArmedState, DeviceType
from ..exceptions import VivintSkyApiError, VivintSkyGrpcError
from ..proto import security_pb2
from ..utils import add_async_job, first_or_none
from . import VivintDevice, get_device_class

if TYPE_CHECKING:
    from ..system import System

_LOGGER = logging.getLogger(__name__)

DEVICE_DELETED = "device_deleted"
DEVICE_DISCOVERED = "device_discovered"

# the security service's arm state for each armed state it can set
SERVICE_ARM_STATES = {
    ArmedState.ARMED_STAY: security_pb2.ArmSecurityRequest.ARM_STATE_ARMED_STAY,
    ArmedState.ARMED_AWAY: security_pb2.ArmSecurityRequest.ARM_STATE_ARMED_AWAY,
}


class AlarmPanel(VivintDevice):
    """Describe a Vivint alarm panel."""

    # the security service's id for this panel, once looked up
    _service_id: str | None = None

    def __init__(self, data: dict, system: System):
        """Initialize an alarm panel."""
        self.system = system
        super().__init__(data)
        self.devices: list[VivintDevice] = []
        self.unregistered_devices: dict[int, tuple] = {}
        self._undiscovered_ids: set[int] = set()
        self.__changed_by: str | None = None
        self.__changed_by_message: str | None = None

        self.__parse_data(data=data, init=True)

        # store a reference to the physical panel device
        self.__panel_credentials: dict = {}
        self.__panel = first_or_none(
            self.devices,
            lambda device: (
                DeviceType(device.data.get(Attribute.TYPE)) == DeviceType.PANEL
            ),
        )

    def __repr__(self) -> str:
        """Return custom __repr__ of device."""
        return f"<{self.__class__.__name__} {self.id}, {self.name}: {self.state.name}>"

    @property
    def api(self) -> VivintSkyApi:
        """Return the API."""
        return self.system.api

    @property
    def id(self) -> int:
        """Panel's id."""
        return int(self.data[Attribute.PANEL_ID])

    @property
    def name(self) -> str:
        """Panel's name."""
        return self.system.name

    @property
    def mac_address(self) -> str | None:
        """Panel's MAC Address."""
        if mac := self.data.get(Attribute.MAC_ADDRESS):
            return str(mac)
        if self.__panel and (mac := self.__panel.data.get(Attribute.WIFI_AP_MAC)):
            return str(mac)
        return None

    @property
    def manufacturer(self) -> str:
        """Return Vivint as the manufacturer of this panel."""
        return "Vivint"

    @property
    def model(self) -> str:
        """Return the model of the physical panel."""
        return (
            "Sky Control"
            if self.__panel and self.__panel.data["pant"] == 1
            else "Smart Hub"
        )

    @property
    def software_version(self) -> str | None:
        """Return the software version of the panel."""
        return self.__panel.software_version if self.__panel else None

    @property
    def partition_id(self) -> int:
        """Panel's partition id."""
        return int(self.data[Attribute.PARTITION_ID])

    @property
    def is_disarmed(self) -> bool:
        """Return True if alarm is disarmed."""
        return self.state == ArmedState.DISARMED

    @property
    def is_armed_away(self) -> bool:
        """Return True if alarm is in armed away state."""
        return self.state == ArmedState.ARMED_AWAY

    @property
    def is_armed_stay(self) -> bool:
        """Return True if alarm is in armed stay state."""
        return self.state == ArmedState.ARMED_STAY

    @property
    def state(self) -> ArmedState:
        """Return the panel's armed state."""
        return ArmedState(self.data.get(Attribute.STATE))  # type: ignore

    @property
    def changed_by(self) -> str | None:
        """Return what last armed or disarmed the panel, such as a user's name."""
        return self.__changed_by

    @property
    def changed_by_message(self) -> str | None:
        """Return Vivint's description of what last armed or disarmed the panel."""
        return self.__changed_by_message

    def update_changed_by(
        self, changed_by: str | None, message: str | None = None
    ) -> None:
        """Update what last armed or disarmed the panel."""
        self.__changed_by = changed_by
        self.__changed_by_message = message
        self.emit(UPDATE, {"data": {}})

    @property
    def credentials(self) -> dict:
        """Return the panel credentials."""
        return self.__panel_credentials

    async def set_armed_state(self, state: int) -> None:
        """Set the armed state for a panel.

        Arming and disarming go through the security service, which the Vivint
        app uses in place of the armed states endpoint, and use that endpoint
        only when the service doesn't support the request. The service arms a
        whole system, so a panel on another partition uses the endpoint.
        """
        armed_state = ArmedState(state)
        _LOGGER.debug("Setting %s to %s", self.name, armed_state.name)
        if self.partition_id == 1 and (
            armed_state == ArmedState.DISARMED or armed_state in SERVICE_ARM_STATES
        ):
            try:
                await self.__set_service_armed_state(armed_state)
                return
            except VivintSkyGrpcError as err:
                if err.code != grpc.StatusCode.UNIMPLEMENTED:
                    raise
                _LOGGER.debug(
                    "%s isn't supported for %s, using the armed states endpoint",
                    err.method,
                    self.name,
                )
        await self.api.set_alarm_state(self.id, self.partition_id, state)

    async def __set_service_armed_state(
        self, state: ArmedState, *, entry_delay: bool = True
    ) -> None:
        """Arm or disarm the panel through the security service."""
        if not self._service_id:
            security_state = await self.api.get_security_state(self.id)
            if not security_state.vendor_device_id:
                raise VivintSkyApiError(
                    f"The security service didn't return an id for {self.name}"
                )
            self._service_id = security_state.vendor_device_id
        if state == ArmedState.DISARMED:
            await self.api.disarm_security(self.id, self._service_id)
        else:
            await self.api.arm_security(
                self.id,
                self._service_id,
                SERVICE_ARM_STATES[state],
                disable_entry_delay=not entry_delay,
            )

    async def trigger_alarm(self) -> None:
        """Trigger an alarm."""
        _LOGGER.debug("Triggering an alarm on %s", self.name)
        await self.api.trigger_alarm(self.id, self.partition_id)

    async def disarm(self) -> None:
        """Disarm the alarm."""
        await self.set_armed_state(ArmedState.DISARMED)

    async def arm_stay(self, *, entry_delay: bool = True) -> None:
        """Set the alarm to armed stay.

        Without `entry_delay`, opening a door triggers the alarm immediately.
        Only the security service can arm that way, so this raises instead of
        using the armed states endpoint, which would keep the delay. Vivint
        reports the panel as armed stay either way.
        """
        if entry_delay:
            await self.set_armed_state(ArmedState.ARMED_STAY)
            return
        if self.partition_id != 1:
            raise VivintSkyApiError(
                f"{self.name} can't be armed without an entry delay, as it isn't on "
                "the first partition"
            )
        _LOGGER.debug("Setting %s to ARMED_STAY without an entry delay", self.name)
        await self.__set_service_armed_state(ArmedState.ARMED_STAY, entry_delay=False)

    async def arm_away(self) -> None:
        """Set the alarm to armed away."""
        await self.set_armed_state(ArmedState.ARMED_AWAY)

    async def get_panel_credentials(self, refresh: bool = False) -> dict:
        """Get the panel credentials."""
        if refresh or not self.__panel_credentials:
            self.__panel_credentials = await self.api.get_panel_credentials(self.id)
        return self.__panel_credentials

    async def get_software_update_details(self) -> dict[str, bool | str]:
        """Get the software update details."""
        if not self.system.is_admin:
            _LOGGER.warning(
                "%s - Cannot get software update details as user is not an admin",
                self.name,
            )
            details = {}
        else:
            details = await self.api.get_system_update(self.id)
        return {
            "available": details.get(PanelUpdateAttribute.AVAILABLE, False),
            "available_version": details.get(
                PanelUpdateAttribute.AVAILABLE_VERSION, ""
            ),
            "current_version": details.get(PanelUpdateAttribute.CURRENT_VERSION, ""),
            "update_reason": details.get(PanelUpdateAttribute.UPDATE_REASON, ""),
        }

    async def update_software(self) -> bool:
        """Update the panel software version."""
        if not self.system.is_admin:
            _LOGGER.warning(
                "%s - Cannot update software as user is not an admin", self.name
            )
            return False
        try:
            await self.api.update_panel_software(self.id)
        except VivintSkyApiError as err:
            _LOGGER.error("%s - %s", self.name, err)
            return False
        return True

    async def reboot(self) -> None:
        """Reboot the panel."""
        if not self.system.is_admin:
            _LOGGER.warning(
                "%s - Cannot reboot panel as user is not an admin", self.name
            )
            return
        await self.api.reboot_panel(self.id)

    def get_devices(
        self, device_types: set[type[VivintDevice]] | None = None
    ) -> list[VivintDevice]:
        """Get a list of associated devices, including those of a subclass of a type."""
        devices: list[VivintDevice] = []

        if device_types:
            types = tuple(device_types)
            devices = [device for device in self.devices if isinstance(device, types)]
        else:
            devices = self.devices

        return devices

    def refresh(self, data: dict, new_device: bool = False) -> None:
        """Refresh the alarm panel."""
        if not new_device:
            self.update_data(data, override=True)
        else:
            raw_devices = self.data[Attribute.DEVICES]
            for device_data in data[Attribute.DEVICES]:
                index = next(
                    (
                        i
                        for i, raw in enumerate(raw_devices)
                        if raw.get(Attribute.ID) == device_data.get(Attribute.ID)
                    ),
                    None,
                )
                if index is None:
                    raw_devices.append(device_data)
                else:
                    raw_devices[index] = device_data

        self.__parse_data(data)

    def handle_pubnub_message(self, message: dict) -> None:
        """Handle a pubnub message."""
        operation = message.get(PubNubMessageAttribute.OPERATION)
        data = message.get(PubNubMessageAttribute.DATA)
        if not data:
            _LOGGER.debug(
                "Ignoring account partition message for panel %s, partition %s (no data provided): %s",
                self.id,
                self.partition_id,
                message,
            )
            return

        if not data.get(PubNubMessageAttribute.DEVICES):
            # this message is for the panel itself
            self.update_data(data)
        else:
            # this is a message for one (or more) of the attached devices
            devices_data = data[PubNubMessageAttribute.DEVICES]
            if operation == PubNubOperatorAttribute.CREATE:
                known_ids = {device.id for device in self.devices}
                created = [
                    device_data
                    for device_data in devices_data
                    if device_data.get("_id")
                ]
                if created:
                    self.refresh(
                        data={**data, PubNubMessageAttribute.DEVICES: created},
                        new_device=True,
                    )

            for device_data in devices_data:
                device_id = device_data.get("_id")
                if not device_id:
                    _LOGGER.debug("No device id")
                    continue

                if operation == PubNubOperatorAttribute.CREATE:
                    if (
                        device_id in known_ids
                        and device_id not in self._undiscovered_ids
                    ):
                        _LOGGER.debug(
                            "Device %s is already known, so it is not announced again",
                            device_id,
                        )
                    else:
                        # a message that lists the device twice announces it once
                        known_ids.add(device_id)
                        self._undiscovered_ids.discard(device_id)
                        add_async_job(self.handle_new_device, device_id)
                else:
                    device = first_or_none(
                        self.devices,
                        lambda device, device_id=device_id: device.id == device_id,  # type: ignore
                    )
                    if not device:
                        _LOGGER.debug(
                            "Ignoring message for device %s (device not found)",
                            device_id,
                        )
                        continue

                    # for the sake of consistency, we also need to update the panel's raw data
                    raw_device_data = first_or_none(
                        self.data[Attribute.DEVICES],
                        lambda raw_device_data,  # type: ignore
                        device_data=device_data: (
                            raw_device_data["_id"] == device_data["_id"]
                        ),
                    )

                    if operation == PubNubOperatorAttribute.DELETE:
                        self.devices.remove(device)
                        self._undiscovered_ids.discard(device.id)
                        if raw_device_data is not None:
                            self.data[Attribute.DEVICES].remove(raw_device_data)
                        self.unregistered_devices[device.id] = (
                            device.name,
                            device.device_type,
                        )
                        self.emit(DEVICE_DELETED, {"device": device})
                    else:
                        device.handle_pubnub_message(device_data)
                        assert raw_device_data
                        raw_device_data.update(device_data)

    async def handle_new_device(self, device_id: int) -> None:
        """Handle a new device."""
        device = first_or_none(self.devices, lambda device: device.id == device_id)
        assert device
        try:
            while not device.is_valid:
                await asyncio.sleep(1)
                if device.id in self.unregistered_devices:
                    return
            resp = await self.api.get_device_data(self.id, device_id)
            data = resp[SystemAttribute.SYSTEM][SystemAttribute.PARTITION][0]
            self.refresh(data, new_device=True)
            self._undiscovered_ids.discard(device.id)
            self.emit(DEVICE_DISCOVERED, {"device": device})
        except VivintSkyApiError:
            self._retry_discovery(device)
            _LOGGER.error("Error getting new device data for device %s", device_id)
        except Exception:
            self._retry_discovery(device)
            raise

    def _retry_discovery(self, device: VivintDevice) -> None:
        """Let a later create message for a device try to discover it again.

        A device that was deleted, and possibly replaced by one with the same id, while
        its discovery ran is left alone.
        """
        if any(known is device for known in self.devices):
            self._undiscovered_ids.add(device.id)

    def __parse_data(self, data: dict, init: bool = False) -> None:
        """Parse the alarm panel data."""
        for device_data in data[Attribute.DEVICES]:
            device: VivintDevice | None = None
            if not init:
                device = first_or_none(
                    self.devices,
                    lambda device, device_data=device_data: (  # type: ignore
                        device.id == device_data[Attribute.ID]
                    ),
                )
            if device:
                device.update_data(device_data, override=True)
            else:
                self.__parse_device_data(device_data=device_data)
                if not init:
                    # found after setup and not announced yet, so its create message
                    # announces it, even when a refresh found it first
                    self._undiscovered_ids.add(device_data[Attribute.ID])

        if data.get(Attribute.UNREGISTERED):
            self.unregistered_devices = {
                device[Attribute.ID]: (
                    device[Attribute.NAME],
                    DeviceType(device[Attribute.TYPE]),
                )
                for device in data[Attribute.UNREGISTERED]
            }

    def __parse_device_data(self, device_data: dict) -> None:
        """Parse device data and optionally emit a device discovered event."""
        device_class = get_device_class(device_data[Attribute.TYPE])
        device = device_class(device_data, self)
        self.devices.append(device)
