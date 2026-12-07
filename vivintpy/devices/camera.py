"""Module that implements the Camera class."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from enum import IntEnum
from typing import cast
from urllib.parse import quote

from ..const import CameraAttribute as Attribute
from ..const import PanelCredentialAttribute
from . import VivintDevice
from .alarm_panel import AlarmPanel

_LOGGER = logging.getLogger(__name__)

# Some Vivint supported cameras may be connected directly to your local network
# and the Vivint API reports these as having direct access availiable (cda).
# Ping cameras (alpha_cs6022_camera_device) can be setup to connect to your own
# Wi-Fi via a complicated process involving removing and resetting the camera,
# initiating WPS on your Wi-Fi and the Ping camera, and then adding a new camera
# from the panel within a limited timeframe. The Ping camera, however, seems to
# still have a VPN connection with the panel that prevents direct access except
# on very rare occasions. As such, we want to skip this model from direct access.
SKIP_DIRECT = ["alpha_cs6022_camera_device"]

DOORBELL_DING = "doorbell_ding"
MOTION_DETECTED = "motion_detected"
THUMBNAIL_READY = "thumbnail_ready"
VIDEO_READY = "video_ready"

CAMERA_INFO_MAP = {
    "alpha_cs6022_camera_device": ("Vivint", "Indoor Camera (CS6022)"),
    "camera_device": (None, "Generic Camera Device"),
    "hd100_camera_device": ("LG", "HD 100 Camera"),
    "lgit_hd110_camera_device": ("LG", "HD 110 Camera"),
    "panel_camera_device": (None, "Panel Camera"),
    "touch_link_camera_device": (None, "Panel Camera"),
    "vivint_dbc300_camera_device": ("Vivint", "Doorbell Camera Pro Gen 1 (DBC300)"),
    "vivint_dbc301_camera_device": ("Vivint", "Doorbell Camera Pro Gen 1 (DBC301)"),
    "vivint_dbc350_camera_device": ("Vivint", "Doorbell Camera Pro Gen 2 (DBC350)"),
    "vivint_idc350_camera_device": ("Vivint", "Indoor Camera Pro (IDC350)"),
    "vivint_odc300_camera_device": ("Vivint", "Outdoor Camera Pro Gen 1 (ODC300)"),
    "vivint_odc350_camera_device": ("Vivint", "Outdoor Camera Pro Gen 2 (ODC350)"),
    "vivotek_520ir_camera_device": ("Vivotek", "Fixed Camera (V520IR)"),
    "vivotek_620pt_camera_device": ("Vivotek", "Pan and Tilt Camera (V620PT)"),
    "vivotek_720_camera_device": ("Vivotek", "Outdoor Camera (V720)"),
    "vivotek_720w_camera_device": ("Vivotek", "Wireless Outdoor Camera (V720W)"),
    "vivotek_721w_camera_device": ("Vivotek", "Wireless Outdoor Camera (V721W)"),
    "vivotek_cc8130_camera_device": ("Vivotek", "Dome Camera (CC8130)"),
    "vivotek_db8331w_camera_device": ("Vivotek", "Doorbell Camera (DB8331W)"),
    "vivotek_db8332_camera_device": ("Vivotek", "Doorbell Camera v2 (DB8332)"),
    "vivotek_db8332s1_camera_device": ("Vivotek", "Doorbell Camera 2S1 (DB8332S1)"),
    "vivotek_db8332sw_camera_device": ("Vivotek", "Doorbell Camera v2s (DB8332SW)"),
    "vivotek_fd8134v_camera_device": ("Vivotek", "Dome Camera (FD8134V)"),
    "vivotek_fd8151v_camera_device": ("Vivotek", "Dome Camera (FD8151V)"),
    "vivotek_hd400w_camera_device": ("Vivotek", "Outdoor Camera v2 (HD400W)"),
    "vivotek_hdp450_camera_device": ("Vivotek", "Outdoor Camera (HDP450)"),
}


def _with_credentials(url: str, username: str, password: str) -> str:
    """Return a URL with credentials, encoded so any character in them works."""
    scheme, rest = url.split("://", 1)
    return f"{scheme}://{quote(str(username), safe='')}:{quote(str(password), safe='')}@{rest}"


class RtspUrlType(IntEnum):
    """Helper class for getting a specific RTSP URL.

    DIRECT - Local access through your router
    PANEL - Local access through your panel
    EXTERNAL - External access through the Vivint cloud
    """

    LOCAL = 0
    PANEL = 1
    EXTERNAL = 2


class Camera(VivintDevice):
    """Represents a Vivint camera."""

    alarm_panel: AlarmPanel

    def __init__(self, data: dict, alarm_panel: AlarmPanel):
        """Initialize a camera."""
        super().__init__(data, alarm_panel)
        if camera_info := CAMERA_INFO_MAP.get(self.data[Attribute.ACTUAL_TYPE]):
            self._manufacturer = camera_info[0]
            self._model = camera_info[1]
        else:
            manufacturer_and_model = self.data[Attribute.ACTUAL_TYPE].split("_")[0:2]
            self._manufacturer = manufacturer_and_model[0].title()
            self._model = manufacturer_and_model[1].upper()

    @property
    def serial_number(self) -> str:
        """Return the camera's mac address as the serial number."""
        return self.mac_address

    @property
    def software_version(self) -> str | None:
        """Return the camera's software version."""
        if (version := self.data.get(Attribute.SOFTWARE_VERSION)) is not None:
            return str(version)
        return None

    @property
    def capture_clip_on_motion(self) -> bool:
        """Return True if capture clip on motion is active."""
        return bool(self.data[Attribute.CAPTURE_CLIP_ON_MOTION])

    @property
    def extend_chime_enabled(self) -> bool:
        """Return True if used as doorbell chime extender."""
        return cast(bool, self.data.get(Attribute.CAMERA_EXTEND_CHIME_ENABLED, False))

    @property
    def ip_address(self) -> str:
        """Camera's IP address."""
        return str(self.data[Attribute.CAMERA_IP_ADDRESS])

    @property
    def is_in_deter_mode(self) -> bool:
        """Return True if deter mode is active."""
        return bool(self.data[Attribute.DETER_ON_DUTY])

    @property
    def mac_address(self) -> str:
        """Camera's MAC Address."""
        return str(self.data[Attribute.CAMERA_MAC])

    @property
    def is_in_privacy_mode(self) -> bool:
        """Return True if privacy mode is active."""
        return bool(self.data[Attribute.CAMERA_PRIVACY])

    @property
    def is_online(self) -> bool:
        """Return True if camera is online."""
        return bool(self.data[Attribute.ONLINE])

    @property
    def wireless_signal_strength(self) -> int:
        """Camera's wireless signal strength."""
        return int(self.data[Attribute.WIRELESS_SIGNAL_STRENGTH])

    async def request_thumbnail(self) -> None:
        """Request a new thumbnail for the camera."""
        await self.api.request_camera_thumbnail(
            self.alarm_panel.id, self.alarm_panel.partition_id, self.id
        )

    @property
    def thumbnail_date(self) -> datetime | None:
        """Return when the latest camera thumbnail was taken, if there is one.

        The date may or may not have fractional seconds and a trailing "Z".
        """
        if not (value := self.data.get(Attribute.CAMERA_THUMBNAIL_DATE)):
            return None
        try:
            date = datetime.fromisoformat(value.removesuffix("Z"))
        except (TypeError, ValueError):
            _LOGGER.debug("%s has an invalid thumbnail date: %s", self.name, value)
            return None
        return date.replace(tzinfo=UTC) if date.tzinfo is None else date

    async def get_thumbnail_url(self) -> str | None:
        """Return the latest camera thumbnail URL, if there is a thumbnail."""
        if not (thumbnail_date := self.thumbnail_date):
            return None
        return await self.api.get_camera_thumbnail_url(
            self.alarm_panel.id,
            self.alarm_panel.partition_id,
            self.id,
            int(thumbnail_date.timestamp() * 1000),
        )

    def get_rtsp_access_url(
        self, access_type: RtspUrlType = RtspUrlType.LOCAL, hd: bool = True
    ) -> str | None:
        """Return the rtsp URL for the camera, or None if it doesn't have one.

        The external URL is the Vivint cloud's TLS one, as the app uses, so it starts
        with rtsps://. Cameras without it get the older plain rtsp:// one.
        """
        if access_type == RtspUrlType.LOCAL:
            if not self.data.get(Attribute.CAMERA_DIRECT_AVAILABLE) or (
                self.data.get(Attribute.ACTUAL_TYPE) in SKIP_DIRECT
            ):
                return None
            path = self.data[
                Attribute.CAMERA_DIRECT_STREAM_PATH
                if hd
                else Attribute.CAMERA_DIRECT_STREAM_PATH_STANDARD
            ]
            return _with_credentials(
                f"rtsp://{self.ip_address}:{self.data[Attribute.CAMERA_IP_PORT]}/{path}",
                self.data[Attribute.USERNAME],
                self.data[Attribute.PASSWORD],
            )
        if not (credentials := self.alarm_panel.credentials):
            _LOGGER.error(
                "You must call `get_panel_credentials` before getting the RTSP url via the panel or Vivint cloud."
            )
            return None
        if access_type == RtspUrlType.PANEL:
            url = self._first_url(
                Attribute.CAMERA_INTERNAL_STREAM_URL
                if hd
                else Attribute.CAMERA_INTERNAL_STREAM_URL_STANDARD
            )
        elif url := self._first_url(
            Attribute.CAMERA_EXTERNAL_TLS_STREAM_URL
            if hd
            else Attribute.CAMERA_EXTERNAL_TLS_STREAM_URL_STANDARD
        ):
            # It says rtsp://, but the app always opens it over TLS, and plain
            # RTSP is refused
            url = "rtsps://" + url.split("://", 1)[-1]
        else:
            url = self._first_url(
                Attribute.CAMERA_EXTERNAL_STREAM_URL
                if hd
                else Attribute.CAMERA_EXTERNAL_STREAM_URL_STANDARD
            )
        if not url:
            return None
        return _with_credentials(
            url,
            credentials[PanelCredentialAttribute.NAME],
            credentials[PanelCredentialAttribute.PASSWORD],
        )

    def _first_url(self, key: str) -> str | None:
        """Return the first URL the camera's data lists under a key, if any."""
        urls = self.data.get(key)
        if isinstance(urls, str):
            return urls or None
        return urls[0] if urls else None

    async def get_rtsp_url(
        self,
        internal: bool = False,
        hd: bool = False,  # pylint: disable=invalid-name
    ) -> str | None:
        """Return the rtsp URL for the camera."""
        await self.alarm_panel.get_panel_credentials()
        access_type = RtspUrlType.PANEL if internal else RtspUrlType.EXTERNAL
        return self.get_rtsp_access_url(access_type, hd)

    async def get_direct_rtsp_url(
        self,
        hd: bool = False,  # pylint: disable=invalid-name
    ) -> str | None:
        """Return the direct rtsp url for this camera, in HD if requested, if any."""
        return self.get_rtsp_access_url(RtspUrlType.LOCAL, hd)

    async def reboot(self) -> None:
        """Reboot the camera."""
        await self.api.reboot_camera(
            self.alarm_panel.id, self.id, self.device_type.value
        )

    async def set_as_doorbell_chime_extender(self, state: bool) -> None:
        """Set use as doorbell chime extender."""
        await self.api.set_camera_as_doorbell_chime_extender(
            self.alarm_panel.id, self.id, state
        )

    async def set_privacy_mode(self, state: bool) -> None:
        """Set privacy mode."""
        if not self.alarm_panel.system.is_admin:
            _LOGGER.warning(
                "%s - Cannot set privacy mode as user is not an admin", self.name
            )
            return
        await self.api.set_camera_privacy_mode(self.alarm_panel.id, self.id, state)

    async def set_deter_mode(self, state: bool) -> None:
        """Set deter mode."""
        if not self.alarm_panel.system.is_admin:
            _LOGGER.warning(
                "%s - Cannot set deter mode as user is not an admin", self.name
            )
            return
        await self.api.set_camera_deter_mode(self.alarm_panel.id, self.id, state)

    def handle_pubnub_message(self, message: dict) -> None:
        """Handle a pubnub message addressed to this camera."""
        super().handle_pubnub_message(message)

        event = None

        if message.get(Attribute.CAMERA_THUMBNAIL_DATE):
            event = THUMBNAIL_READY
        elif message.get(Attribute.DING_DONG):
            event = DOORBELL_DING
        elif message.keys() == {Attribute.ID, Attribute.TYPE}:
            event = VIDEO_READY
        elif message.get(Attribute.VISITOR_DETECTED) or message.keys() in [
            {Attribute.ID, Attribute.ACTUAL_TYPE, Attribute.STATE},
            {Attribute.ID, Attribute.DETER_ON_DUTY, Attribute.TYPE},
        ]:
            event = MOTION_DETECTED

        if event is not None:
            self.emit(event, {"message": message})

        _LOGGER.debug("Message received by %s: %s", self.name, message)
