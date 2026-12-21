"""Module that implements the System class."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable
from contextlib import aclosing
from datetime import datetime, timedelta

from aiohttp import ClientError

from .api import VivintSkyApi
from .const import HistoryAttribute, PubNubMessageAttribute
from .const import SystemAttribute as Attribute
from .devices.alarm_panel import DEVICE_DELETED, DEVICE_DISCOVERED, AlarmPanel
from .devices.climate_thermostat import ClimateThermostat
from .devices.thermostat import Thermostat
from .entity import Entity
from .enums import ArmedState
from .exceptions import (
    VivintError,
    VivintSkyApiAuthenticationError,
    VivintSkyApiError,
    VivintSkyApiMfaRequiredError,
)
from .proto import climate_pb2
from .spacemonkey import SpaceMonkeyDvr, find_dvr_service_id
from .user import User
from .utils import first_or_none

_LOGGER = logging.getLogger(__name__)

# What Vivint reports for anything at the panel that it doesn't name a user for
CHANGED_BY_PANEL = "panel"
# History icons for the states that are recorded there. Exit delays aren't recorded
# until they finish, when another event is sent with the armed state.
HISTORY_ICONS = {
    ArmedState.DISARMED: "disarmed",
    ArmedState.ARMED_STAY: "armed_stay",
    ArmedState.ARMED_AWAY: "armed_away",
}
HISTORY_RETRY_DELAYS = (0.5, 1, 2, 4)
HISTORY_TIME_TOLERANCE = timedelta(seconds=5)
CLIMATE_RETRY_MIN = 5
CLIMATE_RETRY_MAX = 300
CLIMATE_REFRESH_DELAY = 2
# the shortest time between asking the service for a full listing
CLIMATE_RESYNC_INTERVAL = 60
# how long a refresh doesn't ask again after finding a system without thermostats
CLIMATE_EMPTY_RECHECK = 600
_PANEL_DEVICE_URN = re.compile(r"^urn:vivint:panel:(\d+):(\d+)$")


class System(Entity):
    """Describe a vivint system."""

    def __init__(self, data: dict, api: VivintSkyApi, *, name: str, is_admin: bool):
        """Initialize a system."""
        super().__init__(data)
        self._api = api
        self._name = name
        self._is_admin = is_admin
        self.__changed_by_lookup: asyncio.Task | None = None
        self.alarm_panels: list[AlarmPanel] = [
            AlarmPanel(panel_data, self)
            for panel_data in self.data[Attribute.SYSTEM][Attribute.PARTITION]
        ]
        self.users = [
            User(user_data, self)
            for user_data in self.data[Attribute.SYSTEM][Attribute.USERS]
        ]
        self._dvr = SpaceMonkeyDvr.from_system_data(api, data)
        self._stale_dvrs: list[SpaceMonkeyDvr] = []
        self._climate_task: asyncio.Task | None = None
        self._climate_refresh_task: asyncio.Task | None = None
        self._climate_stream_connected = False
        self._climate_refresh_due: float | None = None
        self._climate_lock = asyncio.Lock()
        self._climate_messages = 0
        self._climate_stopped = False
        self._climate_stops = 0
        self._climate_resync = False
        self._climate_empty_until: float | None = None
        self._climate_sign_in_failed = False
        self._climate_resync_timer: asyncio.TimerHandle | None = None
        self._climate_resynced_at: float | None = None
        for alarm_panel in self.alarm_panels:
            self._watch_for_thermostats(alarm_panel)

    @property
    def dvr(self) -> SpaceMonkeyDvr | None:
        """Return the DVR that stores this system's recordings, if there is one."""
        return self._dvr

    @property
    def api(self) -> VivintSkyApi:
        """Return the API."""
        return self._api

    @property
    def id(self) -> int:  # pylint: disable=invalid-name
        """System's id."""
        return int(self.data[Attribute.SYSTEM][Attribute.PANEL_ID])

    @property
    def is_admin(self) -> bool:
        """Return True if the user is an admin for this system."""
        return self._is_admin

    @property
    def name(self) -> str:
        """System's name."""
        return self._name

    async def refresh(self) -> None:
        """Reload a system's data from the VivintSky API."""
        self._climate_stopped = False
        system_data = await self.api.get_system_data(self.id)
        self._refresh_dvr(system_data)

        for panel_data in system_data[Attribute.SYSTEM][Attribute.PARTITION]:
            alarm_panel = first_or_none(
                self.alarm_panels,
                lambda panel, panel_data=panel_data: (  # type: ignore
                    panel.id == panel_data[Attribute.PANEL_ID]
                    and panel.partition_id == panel_data[Attribute.PARTITION_ID]
                ),
            )
            if alarm_panel:
                alarm_panel.refresh(panel_data)
            else:
                alarm_panel = AlarmPanel(panel_data, self)
                self.alarm_panels.append(alarm_panel)
                self._watch_for_thermostats(alarm_panel)

        await self._close_stale_dvrs()
        self._remove_duplicate_thermostats()
        await self.refresh_climate_devices()

    def _refresh_dvr(self, system_data: dict) -> None:
        """Create, replace or drop the DVR when the system's DVR service changed."""
        service_id = find_dvr_service_id(system_data)
        if self._dvr and self._dvr.dvr_service_id == service_id:
            return
        if self._dvr:
            self._stale_dvrs.append(self._dvr)
        self._dvr = SpaceMonkeyDvr.from_system_data(self.api, system_data)

    async def _close_stale_dvrs(self) -> None:
        """Close replaced DVRs, keeping any that fail so the next refresh retries."""
        batch = list(self._stale_dvrs)
        failed = await self._disconnect_dvrs(batch)
        self._stale_dvrs = [
            dvr for dvr in self._stale_dvrs if dvr not in batch or dvr in failed
        ]

    async def disconnect_dvrs(self) -> None:
        """Disconnect the DVR, and any replaced DVR that could not be closed before."""
        batch = list(self._stale_dvrs)
        if self._dvr:
            batch.append(self._dvr)
        failed = await self._disconnect_dvrs(batch)
        self._stale_dvrs = [
            dvr
            for dvr in self._stale_dvrs
            if dvr is not self._dvr and (dvr not in batch or dvr in failed)
        ]

    @staticmethod
    async def _disconnect_dvrs(dvrs: list[SpaceMonkeyDvr]) -> list[SpaceMonkeyDvr]:
        """Disconnect the DVRs and return the ones that failed."""
        results = await asyncio.gather(
            *(dvr.disconnect() for dvr in dvrs), return_exceptions=True
        )
        failed: list[SpaceMonkeyDvr] = []
        for dvr, result in zip(dvrs, results, strict=True):
            if isinstance(result, BaseException):
                _LOGGER.debug("Error disconnecting from a DVR: %s", result)
                failed.append(dvr)
        return failed

    @property
    def climate_updates_running(self) -> bool:
        """Return `True` if thermostat updates are being received in real time."""
        return (
            self._climate_task is not None
            and not self._climate_task.done()
            and self._climate_stream_connected
        )

    def _watch_for_thermostats(self, alarm_panel: AlarmPanel) -> None:
        """Check for duplicates when a panel reports a thermostat of its own."""

        def _on_discovered(event: dict) -> None:
            device = event["device"]
            # climate thermostats are announced while a listing is being applied,
            # which removes any duplicates itself
            if isinstance(device, Thermostat) and not isinstance(
                device, ClimateThermostat
            ):
                self._remove_duplicate_thermostats()

        alarm_panel.on(DEVICE_DISCOVERED, _on_discovered)

    def _remove_duplicate_thermostats(self) -> None:
        """Remove climate thermostats that the panel now reports itself."""
        self._apply_climate_devices([], set(), snapshot=False)

    async def refresh_climate_devices(self) -> None:
        """Load the thermostats as part of a refresh.

        The thermostats are optional, so a rejected sign-in is logged instead of raised,
        and a system that has none isn't asked again for a while.
        """
        if (
            self._climate_empty_until is not None
            and time.monotonic() < self._climate_empty_until
        ):
            return
        try:
            loaded = await self.load_climate_devices()
        except VivintSkyApiMfaRequiredError:
            raise
        except VivintSkyApiAuthenticationError as err:
            # the first failure of a run is worth reading, the repeats are not
            _LOGGER.log(
                logging.DEBUG if self._climate_sign_in_failed else logging.WARNING,
                "Unable to load thermostats for system %s: %s",
                self.id,
                err,
            )
            self._climate_sign_in_failed = True
            return
        self._climate_sign_in_failed = False
        if loaded:
            self._climate_empty_until = (
                None
                if self._climate_thermostats()
                else time.monotonic() + CLIMATE_EMPTY_RECHECK
            )

    async def load_climate_devices(self) -> bool:
        """Load the thermostats managed by the climate service.

        While real time updates are running they are the source of the thermostats,
        so a load that finds them running, or that they overtake, is dropped. Return
        `True` if the listing was applied.
        """
        # one load at a time, so an older response can't replace a newer one
        async with self._climate_lock:
            if self._climate_stopped or self.climate_updates_running:
                return False
            messages, stops = self._climate_messages, self._climate_stops
            try:
                devices = await self.api.get_climate_devices(self.id)
            except VivintSkyApiAuthenticationError:
                raise
            except (VivintSkyApiError, ClientError, TimeoutError) as err:
                # the thermostats are optional, so the rest of a refresh carries on
                _LOGGER.debug(
                    "Unable to load climate devices for system %s: %s", self.id, err
                )
                return False
            if (
                self._climate_messages != messages
                or self._climate_stops != stops
                or self.climate_updates_running
            ):
                _LOGGER.debug("Ignoring outdated climate devices for %s", self.id)
                return False
            self._apply_climate_devices(
                devices,
                self._climate_thermostats().keys() - {d.id for d in devices},
                snapshot=True,
            )
            return True

    def start_climate_updates(self) -> None:
        """Receive thermostat updates in real time."""
        self._climate_stopped = False
        if self._climate_task is None or self._climate_task.done():
            self._climate_task = asyncio.create_task(self._stream_climate_devices())

    async def stop_climate_updates(self) -> None:
        """Stop receiving thermostat updates."""
        self._climate_stopped = True
        self._climate_stops += 1
        if self._climate_resync_timer:
            self._climate_resync_timer.cancel()
            self._climate_resync_timer = None
        tasks = [
            task for task in (self._climate_task, self._climate_refresh_task) if task
        ]
        # detached first, so a start that runs while they are cancelled gets new ones
        self._climate_task = self._climate_refresh_task = None
        self._climate_stream_connected = False
        self._climate_refresh_due = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def request_climate_refresh(self) -> None:
        """Reload the thermostats soon, unless real time updates are running."""
        if not self.climate_updates_running:
            self._schedule_climate_refresh()

    def _schedule_climate_refresh(self) -> None:
        """Reload the thermostats after the delay, which each call starts again."""
        if self._climate_stopped:
            return
        # every command waits out the delay again, and one that completes while the
        # thermostats are loading gets another load
        self._climate_refresh_due = (
            asyncio.get_running_loop().time() + CLIMATE_REFRESH_DELAY
        )
        if self._climate_refresh_task is None or self._climate_refresh_task.done():
            self._climate_refresh_task = asyncio.create_task(
                self._refresh_climate_devices_later()
            )

    async def _refresh_climate_devices_later(self) -> None:
        """Reload the thermostats after giving the service time to apply a change."""
        loop = asyncio.get_running_loop()
        while self._climate_refresh_due is not None:
            if (delay := self._climate_refresh_due - loop.time()) > 0:
                await asyncio.sleep(delay)
                continue
            self._climate_refresh_due = None
            try:
                await self.load_climate_devices()
            except Exception as err:  # noqa: BLE001
                # nothing is waiting on this, and the next request reports it
                _LOGGER.debug("Unable to reload thermostats: %s", err)

    async def _stream_climate_devices(self) -> None:
        """Apply thermostat updates from the climate service, reconnecting on failure."""
        delay = CLIMATE_RETRY_MIN
        while True:
            # the first message on each connection lists every thermostat
            first = True
            self._climate_resync = False
            try:
                async with aclosing(self.api.stream_climate_devices(self.id)) as stream:
                    async for response in stream:
                        delay = CLIMATE_RETRY_MIN
                        self._climate_stream_connected = True
                        self.update_climate_devices(
                            response.climate_devices,
                            response.deleted_device_ids,
                            snapshot=first,
                        )
                        if first and self._climate_resync_timer:
                            self._climate_resync_timer.cancel()
                            self._climate_resync_timer = None
                        first = False
                        if self._climate_resync:
                            break
            except VivintSkyApiAuthenticationError as err:
                # signing in again would fail the same way, and requests report it
                _LOGGER.debug("Climate updates for system %s stopped: %s", self.id, err)
                self._climate_stream_connected = False
                if self._climate_resync_timer:
                    self._climate_resync_timer.cancel()
                    self._climate_resync_timer = None
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Climate updates for system %s stopped: %s", self.id, err)
            else:
                _LOGGER.debug("Climate updates for system %s ended", self.id)
            self._climate_stream_connected = False
            if self._climate_resync:
                # the service lists every thermostat when a connection starts
                continue
            await asyncio.sleep(delay)
            delay = min(delay * 2, CLIMATE_RETRY_MAX)

    def update_climate_devices(
        self,
        devices: Iterable[climate_pb2.ClimateDevice],
        deleted_ids: Iterable[str] = (),
        *,
        snapshot: bool = False,
    ) -> None:
        """Create, update and remove climate thermostats on the system's panel.

        With `snapshot`, `devices` is the complete list and any other known thermostat
        is removed. An update for a thermostat that isn't known yet only carries what
        changed, so it asks the stream for a full listing instead of creating it.
        """
        devices = list(devices)
        removed_ids = set(deleted_ids)
        if snapshot:
            removed_ids |= self._climate_thermostats().keys() - {d.id for d in devices}
        self._climate_messages += 1
        if self._apply_climate_devices(devices, removed_ids, snapshot=snapshot):
            self._request_climate_resync()

    def _request_climate_resync(self) -> None:
        """Ask the stream to reconnect for a full listing, at most once per interval.

        A request that has to wait is kept, and the stream restarts when the interval
        is over even if it sends nothing more.
        """
        now = time.monotonic()
        wait = (
            0
            if self._climate_resynced_at is None
            else self._climate_resynced_at + CLIMATE_RESYNC_INTERVAL - now
        )
        if wait <= 0:
            self._climate_resynced_at = now
            self._climate_resync = True
            return
        if self._climate_resync_timer is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._climate_resync_timer = loop.call_later(
                wait, self._restart_climate_stream
            )

    def _restart_climate_stream(self) -> None:
        """Reconnect the stream, which starts with a full listing."""
        self._climate_resync_timer = None
        if (
            self._climate_stopped
            or self._climate_task is None
            or self._climate_task.done()
        ):
            return
        self._climate_resynced_at = time.monotonic()
        # the replacement says it is connected when its first response arrives
        self._climate_stream_connected = False
        self._climate_task.cancel()
        self._climate_task = asyncio.create_task(self._stream_climate_devices())

    def _climate_thermostats(self) -> dict[str, ClimateThermostat]:
        """Return the climate thermostats of the system by id."""
        return {
            device.id: device
            for panel in self.alarm_panels
            for device in panel.devices
            if isinstance(device, ClimateThermostat)
        }

    def _apply_climate_devices(
        self,
        devices: list[climate_pb2.ClimateDevice],
        removed_ids: set[str],
        *,
        snapshot: bool,
    ) -> bool:
        """Add, update and remove climate thermostats.

        Return `True` if an update was for a thermostat that isn't known, which only a
        full listing can create.
        """
        if not self.alarm_panels:
            return False
        panel = self.alarm_panels[0]
        known = self._climate_thermostats()
        legacy_keys = {
            (str(panel_.id), str(device.id))
            for panel_ in self.alarm_panels
            for device in panel_.devices
            if isinstance(device, Thermostat)
            and not isinstance(device, ClimateThermostat)
        }
        # a panel thermostat that appeared after its climate twin takes precedence
        duplicate_ids = {
            device_id
            for device_id in known
            if _panel_device_key(device_id) in legacy_keys
        }
        removed_ids |= duplicate_ids

        unknown = False
        for data in devices:
            if data.id in duplicate_ids:
                continue
            if existing := known.get(data.id):
                existing.update_device(data, snapshot=snapshot)
            elif _panel_device_key(data.id) in legacy_keys:
                continue
            elif snapshot:
                device = ClimateThermostat(data, panel)
                panel.devices.append(device)
                panel.emit(DEVICE_DISCOVERED, {"device": device})
            else:
                unknown = True

        for device_id in removed_ids:
            if removed := known.get(device_id):
                owner = removed.alarm_panel or panel
                owner.devices.remove(removed)
                owner.emit(DEVICE_DELETED, {"device": removed})
        return unknown

    def update_user_data(self, data: list[dict]) -> None:
        """Update user data."""
        for d in data:

            def _matches(user: User, _id: str = d["_id"]) -> bool:
                return user.id == _id

            user = first_or_none(self.users, _matches)
            if not user:
                _LOGGER.debug("User not found for system %s: %s", self.id, d)
                return
            user.handle_pubnub_message(d)

    def __update_changed_by(self, data: dict) -> None:
        """
        Update the alarm panels with what armed or disarmed the system.

        These events are sent for the system rather than a partition, so they go to
        the panels in the event's state. They can arrive before the panel's own state
        update, so they go to every panel if none match.

        The history is then checked for Vivint's description of the event, and for the
        name of a key fob or other device that's only reported as the panel. Any newer
        event replaces that lookup.
        """
        for key in (Attribute.SECURITY_ARMED, Attribute.SECURITY_DISARMED):
            if not isinstance(event := data.get(key), dict):
                continue
            state = event.get(Attribute.SECURITY_STATE)
            panels = [panel for panel in self.alarm_panels if panel.state == state]
            panels = panels or self.alarm_panels
            for panel in panels:
                panel.update_changed_by(event.get(Attribute.SECURITY_NAME))
            self.cancel_changed_by_lookup()
            if state in HISTORY_ICONS and event.get(Attribute.SECURITY_TIMESTAMP):
                self.__changed_by_lookup = asyncio.create_task(
                    self.__look_up_changed_by(event, panels)
                )

    def cancel_changed_by_lookup(self) -> None:
        """Cancel any history lookup for what armed or disarmed the system."""
        if self.__changed_by_lookup:
            self.__changed_by_lookup.cancel()
            self.__changed_by_lookup = None

    async def __look_up_changed_by(self, event: dict, panels: list[AlarmPanel]) -> None:
        """Update the panels with what the history has for an event."""
        changed_by = event.get(Attribute.SECURITY_NAME)
        is_device = changed_by == CHANGED_BY_PANEL and not event.get(
            Attribute.SECURITY_USER_ID
        )
        for delay in HISTORY_RETRY_DELAYS:
            await asyncio.sleep(delay)
            try:
                history = await self.api.get_history(self.id)
            except (VivintError, ClientError, TimeoutError, ValueError) as err:
                _LOGGER.debug("Unable to get the history for %s: %s", self.id, err)
                return
            if (match := _find_history_event(event, history)) is not None:
                # The panel's own state update can arrive after the history has this
                # event. If it has moved on instead, the retries just run out.
                state = event.get(Attribute.SECURITY_STATE)
                in_state = [panel for panel in panels if panel.state == state]
                if not in_state:
                    continue
                context = match.get(HistoryAttribute.PANEL_CONTEXT) or {}
                device_name = context.get(HistoryAttribute.DEVICE_NAME)
                for panel in in_state:
                    panel.update_changed_by(
                        device_name if is_device and device_name else changed_by,
                        match.get(HistoryAttribute.MESSAGE),
                    )
                return

    def handle_pubnub_message(self, message: dict) -> None:
        """Handle a pubnub message."""
        if (message_type := message[PubNubMessageAttribute.TYPE]) == "account_system":
            # this is a system message
            operation = message.get(PubNubMessageAttribute.OPERATION)
            data = message.get(PubNubMessageAttribute.DATA)

            if data and operation == "u":
                if Attribute.USERS in data:
                    self.update_user_data(data[Attribute.USERS])
                    del data[Attribute.USERS]
                self.update_data(data)
                self.__update_changed_by(data)

        elif message_type == "account_partition":
            # this is a message for one of the devices attached to this system
            partition_id = message.get(PubNubMessageAttribute.PARTITION_ID)
            if not partition_id:
                _LOGGER.debug(
                    "Ignoring account partition message (no partition id specified for system %s): %s",
                    self.id,
                    message,
                )
                return

            alarm_panel = first_or_none(
                self.alarm_panels,
                lambda panel: (
                    panel.id == self.id and panel.partition_id == partition_id
                ),
            )

            if not alarm_panel:
                _LOGGER.debug(
                    "No alarm panel found for system %s, partition %s",
                    self.id,
                    partition_id,
                )
                return

            alarm_panel.handle_pubnub_message(message)
        elif message_type == "adaptive_home_settings":
            # Smart Comfort's home or away state, which nothing uses yet
            _LOGGER.debug(
                "Ignoring adaptive home settings for system %s: %s", self.id, message
            )
        else:
            _LOGGER.warning(
                "Unknown message received by system %s: %s", self.id, message
            )


def _find_history_event(event: dict, history: list[dict]) -> dict | None:
    """Return the history event for an armed or disarmed event, if it's there."""
    icon = HISTORY_ICONS[event[Attribute.SECURITY_STATE]]
    timestamp = _parse_timestamp(event[Attribute.SECURITY_TIMESTAMP])
    if timestamp is None:
        return None
    for item in history:
        item_timestamp = _parse_timestamp(item.get(HistoryAttribute.TIMESTAMP))
        if (
            item.get(HistoryAttribute.ICON) == icon
            and item_timestamp is not None
            and abs(item_timestamp - timestamp) <= HISTORY_TIME_TOLERANCE
        ):
            return item
    return None


def _parse_timestamp(value: str | None) -> datetime | None:
    """Return a timestamp from Vivint, or None if it isn't valid."""
    try:
        return datetime.fromisoformat(value or "")
    except ValueError:
        _LOGGER.debug("Ignoring an invalid timestamp: %s", value)
        return None


def _panel_device_key(urn: str) -> tuple[str, str] | None:
    """Return the panel id and device id of a `urn:vivint:panel:<panel>:<device>`."""
    if match := _PANEL_DEVICE_URN.match(urn):
        return match.group(1), match.group(2)
    return None
