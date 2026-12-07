"""Test the camera."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from vivintpy.devices.camera import Camera, RtspUrlType
from vivintpy.system import System

PANEL_ID = 1234567890123456
PARTITION_ID = 1
DEVICE_ID = 45


def create_camera(**data: object) -> tuple[Camera, MagicMock]:
    """Return a camera on a panel, with extra device data, and the mocked API."""
    api = MagicMock()
    api.get_camera_thumbnail_url = AsyncMock(return_value="https://thumbnail")
    api.request_camera_thumbnail = AsyncMock()
    api.get_panel_credentials = AsyncMock(
        return_value={"n": "panel", "pswd": "p@ss:w/rd"}
    )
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
                                "t": "camera_device",
                                "act": "vivint_odc300_camera_device",
                                "n": "Driveway",
                                "ol": True,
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
    camera = system.alarm_panels[0].devices[0]
    assert isinstance(camera, Camera)
    return camera, api


@pytest.mark.parametrize(
    "ctd",
    [
        "2026-01-02T03:04:05.678000",
        "2026-01-02T03:04:05.678000Z",
        "2026-01-02T03:04:05.678Z",
    ],
)
async def test_thumbnail_date_with_fractional_seconds(ctd: str) -> None:
    """A thumbnail date is read with or without a trailing Z."""
    camera, _ = create_camera(ctd=ctd)
    assert camera.thumbnail_date == datetime(2026, 1, 2, 3, 4, 5, 678000, UTC)


@pytest.mark.parametrize("ctd", ["2026-01-02T03:04:05", "2026-01-02T03:04:05Z"])
async def test_thumbnail_date_without_fractional_seconds(ctd: str) -> None:
    """A thumbnail date from PubNub has no fractional seconds."""
    camera, _ = create_camera(ctd=ctd)
    assert camera.thumbnail_date == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.mark.parametrize("data", [{}, {"ctd": None}, {"ctd": "not a date"}])
async def test_no_thumbnail(data: dict) -> None:
    """A camera without a valid thumbnail date has no thumbnail URL."""
    camera, api = create_camera(**data)
    assert camera.thumbnail_date is None
    assert await camera.get_thumbnail_url() is None
    api.get_camera_thumbnail_url.assert_not_awaited()


async def test_thumbnail_url() -> None:
    """The thumbnail URL is requested for the thumbnail's time in milliseconds."""
    camera, api = create_camera(ctd="2026-01-02T03:04:05")
    assert await camera.get_thumbnail_url() == "https://thumbnail"
    api.get_camera_thumbnail_url.assert_awaited_once_with(
        PANEL_ID,
        PARTITION_ID,
        DEVICE_ID,
        int(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp() * 1000),
    )


async def test_thumbnail_date_updated_from_pubnub() -> None:
    """A new thumbnail date from PubNub replaces the old one."""
    camera, _ = create_camera(ctd="2026-01-02T03:04:05.000000")
    camera.handle_pubnub_message({"_id": DEVICE_ID, "ctd": "2026-01-02T03:05:00"})
    assert camera.thumbnail_date == datetime(2026, 1, 2, 3, 5, tzinfo=UTC)


# The panel password, URL-encoded
PANEL_PASSWORD = "p%40ss%3Aw%2Frd"
STREAM_URLS = {
    "ciu": ["rtsp://10.0.0.2:8554/Video-45"],
    "cius": ["rtsp://10.0.0.2:8554/Video-45_SD"],
    "ceu": ["rtsp://live.vivint.example:443/10P0P0P2/8554/Video-45"],
    "ceus": ["rtsp://live.vivint.example:443/10P0P0P2/8554/Video-45_SD"],
    "cetu": ["rtsp://v.vivint.example:443/10P0P0P2/8554/Video-45"],
    "cetus": ["rtsp://v.vivint.example:443/10P0P0P2/8554/Video-45_SD"],
}


async def test_panel_stream_urls() -> None:
    """The panel URLs carry the panel's credentials, URL-encoded."""
    camera, _ = create_camera(**STREAM_URLS)
    await camera.alarm_panel.get_panel_credentials()
    assert camera.get_rtsp_access_url(RtspUrlType.PANEL, hd=True) == (
        f"rtsp://panel:{PANEL_PASSWORD}@10.0.0.2:8554/Video-45"
    )
    assert camera.get_rtsp_access_url(RtspUrlType.PANEL, hd=False) == (
        f"rtsp://panel:{PANEL_PASSWORD}@10.0.0.2:8554/Video-45_SD"
    )


async def test_external_stream_urls_use_tls() -> None:
    """The external URLs are the cloud's TLS ones, opened as rtsps://."""
    camera, _ = create_camera(**STREAM_URLS)
    await camera.alarm_panel.get_panel_credentials()
    assert camera.get_rtsp_access_url(RtspUrlType.EXTERNAL, hd=True) == (
        f"rtsps://panel:{PANEL_PASSWORD}@v.vivint.example:443/10P0P0P2/8554/Video-45"
    )
    assert await camera.get_rtsp_url(internal=False, hd=False) == (
        f"rtsps://panel:{PANEL_PASSWORD}@v.vivint.example:443/10P0P0P2/8554/Video-45_SD"
    )


async def test_external_stream_urls_without_tls() -> None:
    """A camera without the cloud's TLS URLs gets the plain ones."""
    urls = {k: v for k, v in STREAM_URLS.items() if k not in ("cetu", "cetus")}
    camera, _ = create_camera(**urls)
    await camera.alarm_panel.get_panel_credentials()
    assert camera.get_rtsp_access_url(RtspUrlType.EXTERNAL, hd=True) == (
        f"rtsp://panel:{PANEL_PASSWORD}@live.vivint.example:443/10P0P0P2/8554/Video-45"
    )


@pytest.mark.parametrize("urls", [{}, {"ciu": [], "ceu": [], "cetu": []}])
async def test_missing_stream_urls(urls: dict) -> None:
    """A camera without a source's URL has no URL for it."""
    camera, _ = create_camera(**urls)
    await camera.alarm_panel.get_panel_credentials()
    assert camera.get_rtsp_access_url(RtspUrlType.PANEL) is None
    assert camera.get_rtsp_access_url(RtspUrlType.EXTERNAL) is None


async def test_stream_urls_need_panel_credentials() -> None:
    """The panel and cloud URLs need the panel's credentials first."""
    camera, _ = create_camera(**STREAM_URLS)
    assert camera.get_rtsp_access_url(RtspUrlType.PANEL) is None


async def test_direct_stream_urls() -> None:
    """The direct URLs carry the camera's own credentials, URL-encoded."""
    camera, _ = create_camera(
        cda=True,
        caip="10.0.0.3",
        cap=554,
        cdp="stream1",
        cdps="stream2",
        un="user",
        pswd="a b#c",
    )
    assert camera.get_rtsp_access_url(RtspUrlType.LOCAL, hd=True) == (
        "rtsp://user:a%20b%23c@10.0.0.3:554/stream1"
    )
    assert await camera.get_direct_rtsp_url(hd=False) == (
        "rtsp://user:a%20b%23c@10.0.0.3:554/stream2"
    )


async def test_no_direct_stream() -> None:
    """A camera without direct access has no direct URL."""
    camera, _ = create_camera(cda=False)
    assert camera.get_rtsp_access_url(RtspUrlType.LOCAL) is None
