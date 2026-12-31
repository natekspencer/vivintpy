"""Module that implements the VivintSkyApi class."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
import urllib.parse
import warnings
from collections.abc import AsyncGenerator, Callable
from typing import Any

import aiohttp
import certifi
import grpc
import jwt
from aiohttp import ClientResponseError
from aiohttp.client import _RequestContextManager
from google.protobuf.message import Message

from .const import (
    AuthenticationResponse,
    HistoryAttribute,
    MfaVerificationResponse,
    SwitchAttribute,
    VivintDeviceAttribute,
)
from .enums import ArmedState, GarageDoorState, ZoneBypass
from .exceptions import (
    VivintSkyApiAuthenticationError,
    VivintSkyApiError,
    VivintSkyApiMfaRequiredError,
    VivintSkyApiRateLimitError,
    VivintSkyGrpcError,
)
from .proto import (
    beam_pb2,
    beam_pb2_grpc,
    climate_pb2,
    climate_pb2_grpc,
    garage_pb2,
    garage_pb2_grpc,
    security_pb2,
    security_pb2_grpc,
)
from .utils import generate_code_challenge, generate_state

_LOGGER = logging.getLogger(__name__)

API_ENDPOINT = "https://www.vivintsky.com/api"
SENSOR_API_ENDPOINT = "https://www.vivintsky.com/sensor-api/v2"
AUTH_ENDPOINT = "https://id.vivint.com"
GRPC_ENDPOINT = "grpc.vivintsky.com:50051"
SERVICE_TIMEOUT = 30
CLIMATE_TIMEOUT = 20
# how long a rejected sign-in is trusted before the climate service is tried again
CLIMATE_REAUTH_PAUSE = 300
CLIMATE_STREAM_OPTIONS = (
    ("grpc.keepalive_time_ms", 60_000),
    ("grpc.keepalive_timeout_ms", 20_000),
    ("grpc.keepalive_permit_without_calls", 1),
)

PASSWORD_DEPRECATION = (
    "Passing password to the constructor is deprecated and will be removed in "
    "2027.1.0. Pass it to connect() instead, so that it isn't stored."
)


class VivintSkyApi:
    """Class to communicate with the VivintSky API."""

    def __init__(
        self,
        username: str,
        password: str | None = None,
        refresh_token: str | None = None,
        client_session: aiohttp.ClientSession | None = None,
        on_refresh_token_changed: Callable[[str], None] | None = None,
    ) -> None:
        """
        Initialize the VivintSky API.

        Refresh tokens can only be used once, and reusing one also invalidates the
        newest token, so `on_refresh_token_changed` should save the new token.

        Passing `password` here is deprecated, pass it to `connect` instead.
        """
        if password is not None:
            warnings.warn(PASSWORD_DEPRECATION, DeprecationWarning, stacklevel=2)
        self.__username = username
        self.__password = password
        self.__refresh_token = refresh_token
        self.__client_session = client_session or self.__get_new_client_session()
        self.__has_custom_client_session = client_session is not None
        self.__on_refresh_token_changed = on_refresh_token_changed
        self.__session_lock = asyncio.Lock()
        self.__code_verifier: str | None = None
        self.__mfa_password: str | None = None
        self.__mfa_pending = False
        self.__mfa_type = "code"
        self.__token: dict | None = None
        self.__climate_rejected_at: float | None = None

    @property
    def tokens(self) -> dict:
        """Return the tokens, if any."""
        return self.__token or {}

    def is_session_valid(self) -> bool:
        """Return `True` if the token is still valid."""
        if self.__token is None:
            return False
        try:
            jwt.decode(
                self.__token["id_token"],
                options={"verify_signature": False, "verify_exp": True},
                leeway=-30,
            )
        except jwt.ExpiredSignatureError:
            return False
        return True

    def _set_deprecated_password(self, password: str | None) -> None:
        """Keep a password from `Account`, which has already warned about it."""
        self.__password = password

    async def connect(self, password: str | None = None) -> dict:
        """
        Connect to VivintSky Cloud Service.

        A password is only needed without a valid refresh token. It's not kept after
        logging in, so if the refresh token stops working, call this with it again.
        """
        # one at a time, as refreshing with the same token twice invalidates it
        async with self.__session_lock:
            if not self.is_session_valid():
                password = password or self.__password
                try:
                    await self.__get_vivintsky_session(self.__username, password)
                except VivintSkyApiMfaRequiredError:
                    # verify_mfa has to send the password again
                    self.__mfa_password = password
                    raise
        authuser_data = await self.get_authuser_data()
        if not authuser_data:
            raise VivintSkyApiAuthenticationError("Unable to login to Vivint")
        return authuser_data

    async def disconnect(self) -> None:
        """Disconnect from VivintSky Cloud Service."""
        self.__mfa_password = None
        self.__mfa_pending = False
        if not self.__has_custom_client_session:
            await self.__client_session.close()

    async def verify_mfa(self, code: str) -> None:
        """Verify multi-factor authentication code."""
        self.__mfa_pending = False
        endpoint = f"{AUTH_ENDPOINT}/idp/api/{'validate' if self.__mfa_type == 'code' else 'submit'}"
        resp = await self.__post(
            endpoint,
            params={"client_id": "ios"},
            data=json.dumps(
                {
                    self.__mfa_type: code,
                    "username": self.__username,
                    "password": self.__mfa_password or self.__password,
                }
            ),
        )
        if resp and "url" in resp:
            resp = await self.__get(path=f"{AUTH_ENDPOINT}{resp['url']}")
            assert resp

            if "location" in resp:
                query = urllib.parse.urlparse(resp["location"]).query
                redirect_params = urllib.parse.parse_qs(query)
                auth_code = redirect_params["code"][0]

                await self.__exchange_auth_code(auth_code)

    async def refresh_token(self, refresh_token: str) -> None:
        """Refresh the token."""
        resp = await self.__post(
            path=f"{AUTH_ENDPOINT}/oauth2/token",
            params={"client_id": "ios"},
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        assert resp
        self.__store_token({"refresh_token": refresh_token, **resp})

    async def get_authorization_code(
        self,
        client_id: str,
        redirect_uri: str,
        *,
        realm: str | None = None,
        scope: str = "openid email",
    ) -> str:
        """
        Get an OAuth authorization code for another Vivint-backed service.

        The request is authorized by the current access token together with the
        identity provider's session cookie. If no code is returned, for example because
        the cookie expired, a full sign-in is done and the request is tried once more.
        """
        if not self.is_session_valid():
            await self.connect()

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
        }
        if realm:
            params["realm"] = realm

        for attempt in (1, 2):
            assert self.__token
            resp = await self.__get(
                f"{AUTH_ENDPOINT}/oauth2/auth",
                headers={
                    "Authorization": f"Bearer {self.__token['access_token']}",
                    "x-vivint-adapter": "BasicAuth",
                },
                params=params,
                allow_redirects=False,
            )
            location = (resp or {}).get("location") or ""
            query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
            if codes := query.get("code"):
                return str(codes[0])
            if attempt == 1:
                # only a full sign-in sets the cookie, and it needs the password
                previous = self.__token
                previous_refresh_token = None
                if self.__password:
                    # clearing it makes connect() sign in with the password instead
                    # of refreshing; connect() never tries this token, so it is
                    # still unused if the sign-in fails
                    previous_refresh_token = self.__refresh_token
                    self.__refresh_token = None
                self.__token = None
                try:
                    await self.connect()
                except BaseException:
                    # keep the old tokens usable if the sign-in didn't replace them
                    if self.__token is None:
                        self.__token = previous
                        if self.__refresh_token is None:
                            self.__refresh_token = previous_refresh_token
                        # the old tokens are valid, so don't leave the API waiting
                        # for MFA that nobody is going to complete
                        self.__mfa_pending = False
                        self.__mfa_password = None
                    raise

        raise VivintSkyApiAuthenticationError(
            "Unable to get an authorization code: "
            + _describe_authorization_failure(resp, query)
        )

    async def get_authuser_data(self) -> dict:
        """
        Get the authuser data.

        Poll the Vivint authuser API endpoint resource to gather user-related data including enumeration of the systems
        that user has access to.
        """
        resp = await self.__get("authuser")
        if not resp:
            raise VivintSkyApiAuthenticationError("Missing auth user data")
        return resp

    async def get_panel_credentials(self, panel_id: int) -> dict:
        """Get the panel credentials."""
        resp = await self.__get(f"panel-login/{panel_id}")
        if not resp:
            raise VivintSkyApiAuthenticationError(
                "Unable to retrieve panel credentials."
            )
        return resp

    async def get_system_data(self, panel_id: int) -> dict:
        """Get the raw data for a system."""
        resp = await self.__get(
            f"systems/{panel_id}",
            headers={"Accept-Encoding": "application/json"},
            params={"includerules": "false"},
        )
        if not resp:
            raise VivintSkyApiError("Unable to retrieve system data")
        return resp

    async def get_history(self, panel_id: int, limit: int = 10) -> list[dict]:
        """Get a system's most recent history events."""
        resp = await self.__get(f"{panel_id}/1/history", params={"lim": limit})
        events = (
            resp.get(HistoryAttribute.EVENTS, False)
            if isinstance(resp, dict)
            else False
        )
        if events is None:
            return []
        if not isinstance(events, list) or not all(
            isinstance(event, dict) for event in events
        ):
            raise VivintSkyApiError("Unable to retrieve the history")
        return events

    async def get_system_update(self, panel_id: int) -> dict:
        """Get panel software update details."""
        resp = await self.__get(
            f"systems/{panel_id}/system-update",
            headers={"Accept-Encoding": "application/json"},
        )
        if not resp:
            raise VivintSkyApiError("Unable to retrieve system update")
        return resp

    async def update_panel_software(self, panel_id: int) -> None:
        """Request a panel software update."""
        if not await self.__post(f"systems/{panel_id}/system-update"):
            raise VivintSkyApiError("Unable to update panel software")

    async def reboot_camera(
        self, panel_id: int, device_id: int, device_type: str
    ) -> None:
        """Reboot a camera."""
        await self._send_grpc(
            "RebootCamera",
            beam_pb2.RebootCameraRequest(  # pylint: disable=no-member
                panel_id=panel_id, device_id=device_id, device_type=device_type
            ),
        )

    async def reboot_panel(self, panel_id: int) -> None:
        """Reboot a panel."""
        if not await self.__post(f"systems/{panel_id}/reboot-panel"):
            raise VivintSkyApiError("Unable to reboot panel")

    async def get_device_data(self, panel_id: int, device_id: int) -> dict:
        """Get the raw data for a device."""
        resp = await self.__get(
            f"system/{panel_id}/device/{device_id}",
            headers={"Accept-Encoding": "application/json"},
        )
        if not resp:
            raise VivintSkyApiError("Unable to retrieve device data")
        return resp

    async def set_alarm_state(
        self, panel_id: int, partition_id: int, state: int
    ) -> None:
        """Set the alarm state."""
        resp = await self.__put(
            f"{panel_id}/{partition_id}/armedstates",
            headers={"Content-Type": "application/json;charset=UTF-8"},
            data=json.dumps(
                {
                    "system": panel_id,
                    "partitionId": partition_id,
                    "armState": state,
                    "forceArm": False,
                }
            ),
        )
        if resp is None:
            _LOGGER.error(
                "Failed to set state to %s for panel %s",
                ArmedState(state).name,
                panel_id,
            )
            raise VivintSkyApiError("Failed to set alarm state")

    async def trigger_alarm(self, panel_id: int, partition_id: int) -> None:
        """Trigger an alarm."""
        if not await self.__post(f"{panel_id}/{partition_id}/alarm"):
            _LOGGER.error("Failed to trigger alarm for panel %s", panel_id)
            raise VivintSkyApiError("Failed to trigger alarm")

    async def set_camera_as_doorbell_chime_extender(
        self, panel_id: int, device_id: int, state: bool
    ) -> None:
        """Set the camera to be used as a doorbell chime extender."""
        await self._send_grpc(
            "SetUseAsDoorbellChimeExtender",
            beam_pb2.SetUseAsDoorbellChimeExtenderRequest(  # pylint: disable=no-member
                panel_id=panel_id,
                device_id=device_id,
                use_as_doorbell_chime_extender=state,
            ),
        )

    async def set_camera_privacy_mode(
        self, panel_id: int, device_id: int, state: bool
    ) -> None:
        """Set the camera privacy mode."""
        await self._send_grpc(
            "SetCameraPrivacyMode",
            beam_pb2.SetCameraPrivacyModeRequest(  # pylint: disable=no-member
                panel_id=panel_id, device_id=device_id, privacy_mode=state
            ),
        )

    async def set_camera_deter_mode(
        self, panel_id: int, device_id: int, state: bool
    ) -> None:
        """Set the camera deter mode."""
        await self._send_grpc(
            "SetDeterOverride",
            beam_pb2.SetDeterOverrideRequest(  # pylint: disable=no-member
                panel_id=panel_id, device_id=device_id, enabled=state
            ),
        )

    async def set_garage_door_state(
        self, panel_id: int, partition_id: int, device_id: int, state: int
    ) -> None:
        """Open/Close garage door."""
        resp = await self.__put(
            f"{panel_id}/{partition_id}/door/{device_id}",
            headers={
                "Content-Type": "application/json;charset=utf-8",
            },
            data=json.dumps(
                {
                    VivintDeviceAttribute.STATE: state,
                    VivintDeviceAttribute.ID: device_id,
                }
            ),
        )
        if resp is None:
            _LOGGER.debug(
                "Failed to set state to %s for garage door %s @ %s:%s",
                GarageDoorState(state).name,
                device_id,
                panel_id,
                partition_id,
            )
            raise VivintSkyApiError("Failed to set garage door state")

    async def get_garage_doors(
        self, system_id: int
    ) -> list[garage_pb2.GarageDoorDevice]:
        """Return the garage doors of a system from the garage service."""
        response = await self._garage_request(
            system_id,
            "GetAllGarageDoors",
            garage_pb2.GetAllGarageDoorsRequest(system_id=system_id),
        )
        return list(response.garage_doors)

    async def open_garage_door(self, system_id: int, vendor_device_id: str) -> None:
        """Open a garage door through the garage service.

        `vendor_device_id` is the id `get_garage_doors` lists for the door.
        """
        await self._garage_request(
            system_id,
            "OpenGarageDoor",
            garage_pb2.OpenGarageDoorRequest(vendor_device_id=vendor_device_id),
        )

    async def close_garage_door(self, system_id: int, vendor_device_id: str) -> None:
        """Close a garage door through the garage service.

        `vendor_device_id` is the id `get_garage_doors` lists for the door.
        """
        await self._garage_request(
            system_id,
            "CloseGarageDoor",
            garage_pb2.CloseGarageDoorRequest(vendor_device_id=vendor_device_id),
        )

    async def get_security_state(
        self, system_id: int
    ) -> security_pb2.GetSecurityStateResponse:
        """Return a system's security state from the security service.

        Its `vendor_device_id` is the security panel's id, which arming and
        disarming take.
        """
        response: security_pb2.GetSecurityStateResponse = await self._service_request(
            system_id,
            security_pb2_grpc.SecurityStub,
            "GetSecurityState",
            security_pb2.GetSecurityStateRequest(system_id=system_id),
        )
        return response

    async def arm_security(
        self,
        system_id: int,
        vendor_device_id: str,
        arm_state: security_pb2.ArmSecurityRequest.ArmState,
        *,
        disable_entry_delay: bool = False,
    ) -> None:
        """Arm a system through the security service.

        `vendor_device_id` is the id `get_security_state` returns. Like the
        Vivint app, this doesn't force arm, and keeps the entry delay unless
        `disable_entry_delay` is set.
        """
        response = await self._service_request(
            system_id,
            security_pb2_grpc.SecurityStub,
            "ArmSecurity",
            security_pb2.ArmSecurityRequest(
                vendor_device_id=vendor_device_id,
                arm_state=arm_state,
                disable_entry_delay=disable_entry_delay,
                force_arm=False,
            ),
        )
        if not response.result:
            raise VivintSkyApiError("The security service didn't arm the system")

    async def disarm_security(self, system_id: int, vendor_device_id: str) -> None:
        """Disarm a system through the security service.

        `vendor_device_id` is the id `get_security_state` returns.
        """
        response = await self._service_request(
            system_id,
            security_pb2_grpc.SecurityStub,
            "DisarmSecurity",
            security_pb2.DisarmSecurityRequest(vendor_device_id=vendor_device_id),
        )
        if not response.result:
            raise VivintSkyApiError("The security service didn't disarm the system")

    async def _garage_request(
        self, system_id: int, method: str, request: Message
    ) -> Any:
        """Send a request to the garage service and return its response."""
        return await self._service_request(
            system_id, garage_pb2_grpc.GarageStub, method, request
        )

    async def _service_request(
        self,
        system_id: int,
        stub_class: Callable[[grpc.aio.Channel], Any],
        method: str,
        request: Message,
    ) -> Any:
        """Send a request to a system's gRPC service and return its response."""
        if not self.is_session_valid():
            await self.connect()
        assert self.__token
        metadata = [
            ("authorization", f"Bearer {self.__token['access_token']}"),
            ("x-viv-system-id", str(system_id)),
        ]
        creds = grpc.ssl_channel_credentials()
        try:
            async with grpc.aio.secure_channel(
                GRPC_ENDPOINT, credentials=creds
            ) as channel:
                stub = stub_class(channel)
                response = await getattr(stub, method)(
                    request, metadata=metadata, timeout=SERVICE_TIMEOUT
                )
        except grpc.aio.AioRpcError as err:
            raise VivintSkyGrpcError(method, err.code(), err.details()) from err
        _LOGGER.debug("Response received from %s", method)
        return response

    async def set_lock_state(
        self, panel_id: int, partition_id: int, device_id: int, locked: bool
    ) -> None:
        """Lock/Unlock door lock."""
        resp = await self.__put(
            f"{panel_id}/{partition_id}/locks/{device_id}",
            headers={
                "Content-Type": "application/json;charset=utf-8",
            },
            data=json.dumps(
                {
                    VivintDeviceAttribute.STATE: locked,
                    VivintDeviceAttribute.ID: device_id,
                }
            ),
        )
        if resp is None:
            _LOGGER.debug(
                "Failed to set state to %s for lock %s @ %s:%s",
                locked,
                device_id,
                panel_id,
                partition_id,
            )
            raise VivintSkyApiError("Failed to set lock state")

    async def set_sensor_state(
        self, panel_id: int, partition_id: int, device_id: int, bypass: bool
    ) -> None:
        """Bypass/unbypass a sensor."""
        resp = await self.__put(
            f"{panel_id}/{partition_id}/sensors/{device_id}",
            headers={
                "Content-Type": "application/json;charset=utf-8",
            },
            data=json.dumps(
                {
                    VivintDeviceAttribute.BYPASSED: ZoneBypass.MANUALLY_BYPASSED
                    if bypass
                    else ZoneBypass.UNBYPASSED,
                    VivintDeviceAttribute.ID: device_id,
                }
            ),
        )
        if resp is None:
            _LOGGER.debug(
                "Failed to set state to %s for sensor %s @ %s:%s",
                "bypassed" if bypass else "unbypassed",
                device_id,
                panel_id,
                partition_id,
            )
            raise VivintSkyApiError("Failed to set sensor state")

    async def set_sensor_chime(
        self, panel_id: int, device_id: int, chime: int | None
    ) -> None:
        """Set the sound a sensor chimes with, or turn its chime off with `None`."""
        resp = await self.__put(
            f"{SENSOR_API_ENDPOINT}/system/{panel_id}/sensors/{device_id}",
            headers={"Content-Type": "application/json;charset=utf-8"},
            data=json.dumps(
                {"chime_enabled": False} if chime is None else {"chime": chime}
            ),
        )
        if resp is None:
            _LOGGER.debug(
                "Failed to set chime to %s for sensor %s @ %s",
                chime,
                device_id,
                panel_id,
            )
            raise VivintSkyApiError("Failed to set sensor chime")

    async def set_switch_state(
        self,
        panel_id: int,
        partition_id: int,
        device_id: int,
        on: bool | None = None,  # pylint: disable=invalid-name
        level: int | None = None,
    ) -> None:
        """Set switch state."""
        # validate input
        if on is None and level is None:
            raise VivintSkyApiError('Either "on" or "level" must be provided.')
        if level and (0 > level or level > 100):
            raise VivintSkyApiError('The value for "level" must be between 0 and 100.')

        data: dict = {SwitchAttribute.ID: device_id}
        if level is None:
            data[SwitchAttribute.STATE] = on
        else:
            data[SwitchAttribute.VALUE] = level

        resp = await self.__put(
            f"{panel_id}/{partition_id}/switches/{device_id}",
            headers={
                "Content-Type": "application/json;charset=utf-8",
            },
            data=json.dumps(data),
        )
        if resp is None:
            _LOGGER.debug(
                "Failed to set %s to %s for switch %s @ %s:%s",
                "on" if level is None else "level",
                on if level is None else level,
                device_id,
                panel_id,
                partition_id,
            )
            raise VivintSkyApiError("Failed to set switch state")

    async def set_thermostat_state(
        self, panel_id: int, partition_id: int, device_id: int, **kwargs: Any
    ) -> None:
        """Set thermostat state."""
        resp = await self.__put(
            f"{panel_id}/{partition_id}/thermostats/{device_id}",
            headers={
                "Content-Type": "application/json;charset=utf-8",
            },
            data=json.dumps(kwargs),
        )
        if resp is None:
            _LOGGER.debug(
                "Failed to set state to %s for thermostat %s @ %s:%s",
                kwargs,
                device_id,
                panel_id,
                partition_id,
            )
            raise VivintSkyApiError("Failed to set thermostat state")

    async def request_camera_thumbnail(
        self, panel_id: int, partition_id: int, device_id: int
    ) -> None:
        """Request the camera thumbnail."""
        try:
            await self.__get(
                f"{panel_id}/{partition_id}/{device_id}/request-camera-thumbnail",
            )
        except ClientResponseError as resp:
            if resp.status < 200 or resp.status > 299:
                _LOGGER.error(
                    "Failed to request thumbnail for camera %s @ %s:%s with status code %s",
                    device_id,
                    panel_id,
                    partition_id,
                    resp.status,
                )

    async def get_camera_thumbnail_url(
        self, panel_id: int, partition_id: int, device_id: int, thumbnail_timestamp: int
    ) -> str | None:
        """Get the camera thumbnail url."""
        try:
            resp = await self.__get(
                f"{panel_id}/{partition_id}/{device_id}/camera-thumbnail",
                params={"time": thumbnail_timestamp},
                allow_redirects=False,
            )
            assert resp
            return resp.get("location")
        except ClientResponseError as resp:
            if resp.status != 302:
                _LOGGER.debug(
                    "Failed to get thumbnail for camera %s @ %s:%s with status code %s",
                    device_id,
                    panel_id,
                    partition_id,
                    resp.status,
                )
            return None

    def __get_new_client_session(self) -> aiohttp.ClientSession:
        """Create a new aiohttp.ClientSession object."""
        ssl_context = ssl.create_default_context(
            purpose=ssl.Purpose.SERVER_AUTH, cafile=certifi.where()
        )
        connector = aiohttp.TCPConnector(enable_cleanup_closed=True, ssl=ssl_context)

        return aiohttp.ClientSession(connector=connector)

    def __store_token(self, token: dict) -> None:
        """Store a token response, keeping the refresh token if it has no new one."""
        previous = self.__refresh_token
        self.__token = {"refresh_token": previous, **token}
        self.__refresh_token = self.__token["refresh_token"]
        self.__mfa_password = None
        if (
            self.__on_refresh_token_changed
            and self.__refresh_token
            and self.__refresh_token != previous
        ):
            self.__on_refresh_token_changed(self.__refresh_token)

    async def __get_vivintsky_session(
        self, username: str, password: str | None
    ) -> None:
        """Perform PKCE oauth login."""
        if self.__refresh_token:
            try:
                await self.refresh_token(self.__refresh_token)
            except VivintSkyApiMfaRequiredError:
                raise
            except VivintSkyApiAuthenticationError as err:
                if not password:
                    raise
                _LOGGER.debug("Refresh token rejected (%s), logging in again", err)
                self.__refresh_token = None
            else:
                if self.is_session_valid():
                    return

        client_id = "ios"
        redirect_uri = "vivint://app/oauth_redirect"
        self.__code_verifier, code_challenge = generate_code_challenge()
        state = generate_state()

        # Signal PKCE to OAuth endpoint to get appropriate cookies
        resp = await self.__get(
            path=f"{AUTH_ENDPOINT}/oauth2/auth",
            params={
                "response_type": "code",
                "client_id": client_id,
                "scope": "openid email devices email_verified",
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            },
            allow_redirects=False,
        )
        assert resp

        if "location" in resp and redirect_uri in resp["location"]:
            query = urllib.parse.urlparse(resp["location"]).query
            redirect_params = urllib.parse.parse_qs(query)
            auth_code = redirect_params["code"][0]

            return await self.__exchange_auth_code(auth_code)

        if not password:
            raise VivintSkyApiAuthenticationError(
                "A password is needed to log in without a valid refresh token"
            )

        # Authenticate with username/password
        resp = await self.__post(
            path=f"{AUTH_ENDPOINT}/idp/api/submit",
            params={
                "client_id": client_id,
            },
            data=json.dumps({"username": username, "password": password}),
        )
        assert resp

        # Check for TOTP/MFA requirement
        if "validate" in resp:
            # SMS/emailed code
            _LOGGER.debug("MFA response: %s", resp)
            self.__mfa_pending = True
            self.__mfa_type = "code"
            raise VivintSkyApiMfaRequiredError(AuthenticationResponse.MFA_REQUIRED)
        if "mfa" in resp:
            # Authenticator app code
            _LOGGER.debug("MFA response: %s", resp)
            self.__mfa_pending = True
            self.__mfa_type = "mfa"
            raise VivintSkyApiMfaRequiredError(AuthenticationResponse.MFA_REQUIRED)

        if "id_token" not in resp:
            # only the keys, since the response may hold tokens
            _LOGGER.debug("Unexpected sign-in response with keys: %s", sorted(resp))

        self.__store_token(resp)

    async def __exchange_auth_code(self, auth_code: str) -> None:
        """Exchange an authorization code for an access token."""
        resp = await self.__post(
            path=f"{AUTH_ENDPOINT}/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "ios",
                "redirect_uri": "vivint://app/oauth_redirect",
                "code": auth_code,
                "code_verifier": self.__code_verifier,
            },
        )
        assert resp
        self.__store_token(resp)

    async def __get(
        self,
        path: str,
        headers: dict | None = None,
        params: dict | None = None,
        allow_redirects: bool | None = None,
    ) -> dict | None:
        """Perform a get request."""
        return await self.__call(
            self.__client_session.get,
            path,
            headers=headers,
            params=params,
            allow_redirects=allow_redirects,
        )

    async def __post(
        self, path: str, data: Any | None = None, params: dict | None = None
    ) -> dict | None:
        """Perform a post request."""
        return await self.__call(
            self.__client_session.post, path, data=data, params=params
        )

    async def __put(
        self, path: str, headers: dict | None = None, data: Any | None = None
    ) -> dict | None:
        """Perform a put request."""
        return await self.__call(
            self.__client_session.put, path, headers=headers, data=data
        )

    async def __call(
        self,
        method: Callable[..., _RequestContextManager],
        path: str,
        headers: dict | None = None,
        params: dict | None = None,
        data: Any | None = None,
        allow_redirects: bool | None = None,
    ) -> dict | None:
        """Perform a request with supplied parameters and reauthenticate if necessary."""
        if AUTH_ENDPOINT not in path and not self.is_session_valid():
            await self.connect()

        if self.__client_session.closed:
            raise VivintSkyApiError("The client session has been closed")

        is_mfa_request = data and "code" in data

        if self.__mfa_pending and not is_mfa_request:
            raise VivintSkyApiMfaRequiredError(AuthenticationResponse.MFA_REQUIRED)

        if AUTH_ENDPOINT not in path and self.__token:
            if not headers:
                headers = {}
            headers["Authorization"] = f"Bearer {self.__token['access_token']}"

        resp = await method(
            path
            # only Vivint's own URLs are sent as given, so the token stays with Vivint
            if is_mfa_request
            or path.startswith((f"{SENSOR_API_ENDPOINT}/", AUTH_ENDPOINT))
            else f"{API_ENDPOINT}/{path}",
            headers=headers,
            params=params,
            data=data,
            allow_redirects=allow_redirects,
        )
        async with resp:
            if resp.content_type != "application/json":
                resp_data = {AuthenticationResponse.MESSAGE: await resp.text()}
            else:
                resp_data = await resp.json(encoding="utf-8")
            if resp.status == 200:
                return resp_data
            if resp.status == 302:
                return {"location": resp.headers.get("Location")}
            if resp.status >= 400 and AUTH_ENDPOINT not in path and not is_mfa_request:
                # sign-in responses are left out so they don't end up in logs
                _LOGGER.debug(
                    "%s %s failed with %s: %s",
                    resp.method,
                    resp.url.path,
                    resp.status,
                    str(resp_data)[:500],
                )
            elif resp.status >= 400 and AUTH_ENDPOINT in path:
                # only the error fields, since sign-in responses can hold tokens
                _LOGGER.debug(
                    "%s %s failed with %s: %s",
                    resp.method,
                    resp.url.path,
                    resp.status,
                    _describe_sign_in_failure(resp_data),
                )
            if resp.status in (400, 401, 403):
                message = (
                    resp_data.get(MfaVerificationResponse.MESSAGE)
                    if is_mfa_request
                    else resp_data.get(AuthenticationResponse.MESSAGE)
                )
                if not message:
                    message = resp_data.get(AuthenticationResponse.ERROR)
                    if AuthenticationResponse.ERROR_DESCRIPTION in resp_data:
                        message = f"{message}: {resp_data[AuthenticationResponse.ERROR_DESCRIPTION]}"
                if not message:
                    message = f"HTTP {resp.status} with no reason"
                if message == AuthenticationResponse.MFA_REQUIRED or is_mfa_request:
                    self.__mfa_pending = True
                    raise VivintSkyApiMfaRequiredError(message)
                cls = VivintSkyApiError
                if AUTH_ENDPOINT in path:
                    cls = VivintSkyApiAuthenticationError
                raise cls(message)
            resp.raise_for_status()
            return None

    async def get_climate_devices(
        self, system_id: int
    ) -> list[climate_pb2.ClimateDevice]:
        """Return the climate devices (thermostats) of a system."""
        response = await self.climate_request(
            "GetClimateDevices",
            climate_pb2.GetClimateDevicesRequest(system_id=system_id),
        )
        return list(response.climate_devices)

    async def stream_climate_devices(
        self, system_id: int
    ) -> AsyncGenerator[climate_pb2.GetClimateDevicesStreamingResponse, None]:
        """Yield climate device updates for a system as they happen."""
        creds = grpc.ssl_channel_credentials()
        for attempt in (1, 2):
            started = time.monotonic()
            metadata = [
                *await self._climate_metadata(),
                ("x-viv-system-id", str(system_id)),
            ]
            received = False
            try:
                async with grpc.aio.secure_channel(
                    GRPC_ENDPOINT, credentials=creds, options=CLIMATE_STREAM_OPTIONS
                ) as channel:
                    stub = climate_pb2_grpc.ClimatePublicStub(channel)  # type: ignore[no-untyped-call]
                    call = stub.GetClimateDevicesStreaming(
                        climate_pb2.GetClimateDevicesStreamingRequest(
                            system_id=system_id
                        ),
                        metadata=metadata,
                    )
                    async for response in call:
                        received = True
                        self._end_climate_pause(started)
                        yield response
                return
            except grpc.aio.AioRpcError as err:
                if not received and err.code() == grpc.StatusCode.UNAUTHENTICATED:
                    await self._retry_after_rejection(attempt, metadata)
                    continue
                raise VivintSkyApiError(
                    _describe_rpc_error("GetClimateDevicesStreaming", err)
                ) from err

    async def climate_request(self, method: str, request: Message) -> Any:
        """Send a request to the climate service and return its response."""
        creds = grpc.ssl_channel_credentials()
        for attempt in (1, 2):
            started = time.monotonic()
            metadata = await self._climate_metadata()
            try:
                async with grpc.aio.secure_channel(
                    GRPC_ENDPOINT, credentials=creds
                ) as channel:
                    stub = climate_pb2_grpc.ClimatePublicStub(channel)  # type: ignore[no-untyped-call]
                    response = await getattr(stub, method)(
                        request, metadata=metadata, timeout=CLIMATE_TIMEOUT
                    )
            except grpc.aio.AioRpcError as err:
                if err.code() == grpc.StatusCode.UNAUTHENTICATED:
                    await self._retry_after_rejection(attempt, metadata)
                    continue
                if err.code() == grpc.StatusCode.RESOURCE_EXHAUSTED:
                    raise VivintSkyApiRateLimitError(
                        _describe_rpc_error(method, err)
                    ) from err
                raise VivintSkyApiError(_describe_rpc_error(method, err)) from err
            # the response has device names, serial numbers and network details
            _LOGGER.debug("Response received from %s", method)
            self._end_climate_pause(started)
            return response

    def _end_climate_pause(self, started: float) -> None:
        """Forget a rejection that a request started after it has got past."""
        rejected_at = self.__climate_rejected_at
        if rejected_at is not None and rejected_at < started:
            self.__climate_rejected_at = None

    async def _retry_after_rejection(
        self, attempt: int, metadata: list[tuple[str, str]]
    ) -> None:
        """Sign in again after the climate service rejected the token, so it is retried.

        If it rejects the new token too, or did so recently, raise an authentication
        error without signing in, so that polling doesn't replace the refresh token
        again and again.
        """
        now = time.monotonic()
        if attempt > 1:
            self.__climate_rejected_at = now
        if self.__climate_rejected_at is not None and (
            attempt > 1 or now - self.__climate_rejected_at < CLIMATE_REAUTH_PAUSE
        ):
            raise VivintSkyApiAuthenticationError(
                "The climate service rejected the Vivint sign-in"
            )
        await self._reauthenticate(metadata)

    async def _reauthenticate(self, metadata: list[tuple[str, str]]) -> None:
        """Sign in again after the service rejected the token in `metadata`.

        Signing in replaces the token only once it succeeds, and a request that finds
        the token already replaced doesn't sign in again.
        """
        rejected = metadata[0][1].removeprefix("Bearer ")
        async with self.__session_lock:
            token = self.__token
            if not token or token.get("access_token") != rejected:
                return
            await self.__renew_session()

    async def __renew_session(self) -> None:
        """Replace the session, which the caller holds the session lock for."""
        try:
            await self.__get_vivintsky_session(self.__username, self.__password)
        except VivintSkyApiMfaRequiredError:
            self.__mfa_password = self.__password
            raise

    async def _climate_metadata(self) -> list[tuple[str, str]]:
        """Return the call metadata for the climate service, renewing the session."""
        # gRPC doesn't use the client session, so honor its closing here
        if self.__client_session.closed:
            raise VivintSkyApiError("The client session has been closed")
        # only the session is renewed, as the climate service needs nothing else, and
        # waiting for the lock also waits for a sign-in in progress
        async with self.__session_lock:
            if not self.is_session_valid():
                await self.__renew_session()
            token = self.__token
        if token is None:
            raise VivintSkyApiAuthenticationError("Not signed in to Vivint")
        return [("authorization", f"Bearer {token['access_token']}")]

    async def _send_grpc(self, method: str, request: Message) -> None:
        """Send a request to the Beam gRPC service, signing in again if necessary."""
        if not self.is_session_valid():
            await self.connect()
        assert self.__token
        metadata = [("token", self.__token["access_token"])]
        creds = grpc.ssl_channel_credentials()
        try:
            async with grpc.aio.secure_channel(
                GRPC_ENDPOINT, credentials=creds
            ) as channel:
                stub = beam_pb2_grpc.BeamStub(channel)  # type: ignore
                response = await getattr(stub, method)(request, metadata=metadata)
        except grpc.aio.AioRpcError as err:
            raise VivintSkyGrpcError(method, err.code(), err.details()) from err
        _LOGGER.debug("Response received from %s: %s", method, response)


def _describe_authorization_failure(
    resp: dict | None, query: dict[str, list[str]]
) -> str:
    """Return what the identity provider said when it didn't issue a code."""
    if error := query.get("error"):
        description = query.get("error_description", [""])[0]
        return f"{error[0]}: {description}" if description else str(error[0])
    if resp and (message := resp.get("message") or resp.get("location")):
        return str(message)[:200]
    return "no response"


def _describe_sign_in_failure(resp_data: Any) -> str:
    """Return the error fields of a failed sign-in response, leaving out the rest."""
    if not isinstance(resp_data, dict):
        return "no details"
    fields = (
        AuthenticationResponse.ERROR,
        AuthenticationResponse.ERROR_DESCRIPTION,
        AuthenticationResponse.MESSAGE,
        MfaVerificationResponse.MESSAGE,
    )
    details = {key: str(resp_data[key])[:200] for key in fields if key in resp_data}
    return str(details) if details else f"keys {sorted(resp_data)}"


def _describe_rpc_error(method: str, err: grpc.aio.AioRpcError) -> str:
    """Return a readable description of a failed gRPC call."""
    return f"{method} failed: {err.code().name}: {err.details()}"
