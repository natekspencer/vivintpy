"""Test the camera requests that go through the Beam gRPC service."""

from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest

from vivintpy.api import VivintSkyApi
from vivintpy.exceptions import VivintSkyApiAuthenticationError, VivintSkyGrpcError
from vivintpy.proto import beam_pb2

PANEL_ID = 1234567890123456
CAMERA_ID = 70

REQUESTS = [
    (
        "reboot_camera",
        "camera_device",
        "RebootCamera",
        beam_pb2.RebootCameraRequest(
            panel_id=PANEL_ID, device_id=CAMERA_ID, device_type="camera_device"
        ),
    ),
    (
        "set_camera_as_doorbell_chime_extender",
        True,
        "SetUseAsDoorbellChimeExtender",
        beam_pb2.SetUseAsDoorbellChimeExtenderRequest(
            panel_id=PANEL_ID, device_id=CAMERA_ID, use_as_doorbell_chime_extender=True
        ),
    ),
    (
        "set_camera_privacy_mode",
        True,
        "SetCameraPrivacyMode",
        beam_pb2.SetCameraPrivacyModeRequest(
            panel_id=PANEL_ID, device_id=CAMERA_ID, privacy_mode=True
        ),
    ),
    (
        "set_camera_deter_mode",
        True,
        "SetDeterOverride",
        beam_pb2.SetDeterOverrideRequest(
            panel_id=PANEL_ID, device_id=CAMERA_ID, enabled=True
        ),
    ),
]


def set_token(api: VivintSkyApi, token: str) -> None:
    """Set the access token of the API's session."""
    api._VivintSkyApi__token = {"access_token": token}  # type: ignore[attr-defined]


async def send(
    call: str, arg: object, rpc: AsyncMock, rpc_name: str, connect: AsyncMock | None
) -> None:
    """Call an API method, with an expired session if there's a `connect` mock."""
    api = VivintSkyApi("user", refresh_token="refresh", client_session=MagicMock())
    set_token(api, "old")
    if connect and not connect.side_effect:
        connect.side_effect = lambda: set_token(api, "new")
    stub = MagicMock(**{rpc_name: rpc})
    with (
        patch.object(api, "is_session_valid", return_value=connect is None),
        patch.object(api, "connect", connect or AsyncMock()),
        patch("vivintpy.api.grpc.aio.secure_channel") as channel,
        patch("vivintpy.api.beam_pb2_grpc.BeamStub", return_value=stub),
    ):
        channel.return_value.__aenter__ = AsyncMock()
        channel.return_value.__aexit__ = AsyncMock(return_value=False)
        await getattr(api, call)(PANEL_ID, CAMERA_ID, arg)


@pytest.mark.parametrize(("call", "arg", "rpc_name", "request_"), REQUESTS)
async def test_request(call: str, arg: object, rpc_name: str, request_: object) -> None:
    """Each camera action sends its request with the token."""
    rpc = AsyncMock()
    await send(call, arg, rpc, rpc_name, connect=None)
    rpc.assert_awaited_once_with(request_, metadata=[("token", "old")])


@pytest.mark.parametrize(("call", "arg", "rpc_name", "request_"), REQUESTS)
async def test_expired_session(
    call: str, arg: object, rpc_name: str, request_: object
) -> None:
    """An expired session is renewed first, and the new token is used."""
    rpc, connect = AsyncMock(), AsyncMock()
    await send(call, arg, rpc, rpc_name, connect)
    connect.assert_awaited_once_with()
    rpc.assert_awaited_once_with(request_, metadata=[("token", "new")])


async def test_session_that_cannot_be_renewed() -> None:
    """A failed sign-in is raised, and nothing is sent."""
    rpc = AsyncMock()
    connect = AsyncMock(side_effect=VivintSkyApiAuthenticationError("signed out"))
    with pytest.raises(VivintSkyApiAuthenticationError):
        await send(
            "set_camera_privacy_mode", True, rpc, "SetCameraPrivacyMode", connect
        )
    rpc.assert_not_awaited()


async def test_rejected_request() -> None:
    """A request the service rejects is raised as a vivintpy error."""
    metadata = grpc.aio.Metadata()
    rpc = AsyncMock(
        side_effect=grpc.aio.AioRpcError(
            grpc.StatusCode.PERMISSION_DENIED, metadata, metadata, "not allowed"
        )
    )
    with pytest.raises(VivintSkyGrpcError, match="not allowed") as err:
        await send("set_camera_privacy_mode", True, rpc, "SetCameraPrivacyMode", None)
    assert err.value.method == "SetCameraPrivacyMode"
    assert err.value.code == grpc.StatusCode.PERMISSION_DENIED
