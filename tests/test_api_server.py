"""Unit tests for the authenticated HTTP download API and its Prometheus metrics."""

import asyncio
import base64
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import REGISTRY, generate_latest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from api_server import create_api_app


def _run(coro):
    return asyncio.run(coro)


class TestApiServerAuthAndMetrics:
    def test_health_is_public(self, tmp_path):
        async def _scenario():
            app = create_api_app(
                download_dir=tmp_path / "dl",
                saved_videos_dir=tmp_path / "saved",
                api_key="test-secret-key",
            )
            async with TestClient(TestServer(app)) as client:
                resp = await client.get("/health")
                assert resp.status == 200
                data = await resp.json()
                assert data["status"] == "ok"

        _run(_scenario())

    def test_missing_or_invalid_api_key_returns_401_and_records_metrics(self, tmp_path):
        async def _scenario():
            app = create_api_app(
                download_dir=tmp_path / "dl",
                saved_videos_dir=tmp_path / "saved",
                api_key="expected-secret-token",
            )
            async with TestClient(TestServer(app)) as client:
                resp_missing = await client.post(
                    "/api/v1/download",
                    json={"url": "https://www.instagram.com/reel/abc123/"},
                )
                assert resp_missing.status == 401

                resp_wrong = await client.post(
                    "/api/v1/download",
                    headers={"X-API-Key": "wrong-token"},
                    json={"url": "https://www.instagram.com/reel/abc123/"},
                )
                assert resp_wrong.status == 401

            metrics_text = generate_latest(REGISTRY).decode("utf-8")
            assert 'mediabot_api_requests_total{endpoint="/api/v1/download",status="unauthorized"}' in metrics_text
            assert 'mediabot_unauthorized_attempts_total{command="api:/api/v1/download"}' in metrics_text

        _run(_scenario())

    def test_fail_closed_when_server_api_key_not_configured(self, tmp_path):
        async def _scenario():
            app = create_api_app(
                download_dir=tmp_path / "dl",
                saved_videos_dir=tmp_path / "saved",
                api_key="",
            )
            async with TestClient(TestServer(app)) as client:
                resp = await client.post(
                    "/api/v1/download",
                    headers={"X-API-Key": "anything"},
                    json={"url": "https://www.instagram.com/reel/abc123/"},
                )
                assert resp.status == 503

        _run(_scenario())

    def test_invalid_url_returns_400(self, tmp_path):
        async def _scenario():
            app = create_api_app(
                download_dir=tmp_path / "dl",
                saved_videos_dir=tmp_path / "saved",
                api_key="expected-secret-token",
            )
            async with TestClient(TestServer(app)) as client:
                resp = await client.post(
                    "/api/v1/download",
                    headers={"X-API-Key": "expected-secret-token"},
                    json={"url": "https://not-supported.example.com/video.mp4"},
                )
                assert resp.status == 400

            metrics_text = generate_latest(REGISTRY).decode("utf-8")
            assert 'mediabot_api_requests_total{endpoint="/api/v1/download",status="bad_request"}' in metrics_text

        _run(_scenario())

    def test_authorized_download_streams_video_metadata_and_records_grafana_metrics(self, tmp_path):
        async def _scenario():
            dl_dir = tmp_path / "dl"
            saved_dir = tmp_path / "saved"
            fake_payload = b"\x00\x00\x00\x20ftypisomFAKE_MP4_PAYLOAD"

            async def fake_download(url: str, out_dir: Path, progress_callback=None):
                out_file = out_dir / "Sample_Reel-abc123.mp4"
                out_file.write_bytes(fake_payload)
                return (
                    True,
                    "Descarga exitosa",
                    out_file,
                    {
                        "id": "abc123",
                        "title": "Sample Reel",
                        "author": "Test Creator",
                        "duration": 15.5,
                        "width": 720,
                        "height": 1280,
                        "description": "Test description",
                        "webpage_url": url,
                        "extractor": "Instagram",
                    },
                )

            app = create_api_app(
                download_dir=dl_dir,
                saved_videos_dir=saved_dir,
                api_key="expected-secret-token",
                api_key_header="X-Custom-Key",
            )
            with patch("api_server.download_video_with_metadata", new=AsyncMock(side_effect=fake_download)):
                async with TestClient(TestServer(app)) as client:
                    resp = await client.post(
                        "/api/v1/download",
                        headers={"X-Custom-Key": "expected-secret-token"},
                        json={"url": "https://www.instagram.com/reel/abc123/", "save": False},
                    )
                    assert resp.status == 200
                    body = await resp.read()
                    assert body == fake_payload
                    assert resp.headers["X-Media-Platform"] == "instagram"
                    decoded_meta = json.loads(
                        base64.b64decode(resp.headers["X-Media-Metadata"]).decode("utf-8")
                    )
                    assert decoded_meta["id"] == "abc123"
                    assert decoded_meta["author"] == "Test Creator"
                    assert decoded_meta["size_bytes"] == len(fake_payload)
                    assert decoded_meta["saved_path"] is None

            # Temp dir must be cleaned up after streaming
            assert list(dl_dir.iterdir()) == []

            metrics_text = generate_latest(REGISTRY).decode("utf-8")
            assert 'mediabot_downloads_total{action="api",platform="instagram",status="success"}' in metrics_text
            assert 'mediabot_api_requests_total{endpoint="/api/v1/download",status="success"}' in metrics_text

        _run(_scenario())

    def test_authorized_download_with_save_persists_to_saved_videos_dir(self, tmp_path):
        async def _scenario():
            dl_dir = tmp_path / "dl"
            saved_dir = tmp_path / "saved"
            fake_payload = b"MP4_SAVED_BYTES_123456"

            async def fake_download(url: str, out_dir: Path, progress_callback=None):
                out_file = out_dir / "Saved_Clip-xyz789.mp4"
                out_file.write_bytes(fake_payload)
                return True, "Descarga exitosa", out_file, {"id": "xyz789", "title": "Saved Clip"}

            app = create_api_app(
                download_dir=dl_dir,
                saved_videos_dir=saved_dir,
                api_key="expected-secret-token",
            )
            with patch("api_server.download_video_with_metadata", new=AsyncMock(side_effect=fake_download)):
                async with TestClient(TestServer(app)) as client:
                    resp = await client.post(
                        "/api/v1/download",
                        headers={"X-API-Key": "expected-secret-token"},
                        json={"url": "https://www.tiktok.com/@user/video/7714507118858079495", "save": True},
                    )
                    assert resp.status == 200
                    assert await resp.read() == fake_payload
                    decoded_meta = json.loads(
                        base64.b64decode(resp.headers["X-Media-Metadata"]).decode("utf-8")
                    )
                    assert decoded_meta["saved_path"] == "tiktok/Saved_Clip-xyz789.mp4"

            saved_file = saved_dir / "tiktok" / "Saved_Clip-xyz789.mp4"
            assert saved_file.exists()
            assert saved_file.read_bytes() == fake_payload

        _run(_scenario())

    def test_metadata_endpoint_requires_auth_and_returns_summary(self, tmp_path):
        async def _scenario():
            app = create_api_app(
                download_dir=tmp_path / "dl",
                saved_videos_dir=tmp_path / "saved",
                api_key="expected-secret-token",
            )
            with patch(
                "api_server.extract_video_metadata",
                new=AsyncMock(return_value=(True, "Metadatos extraídos", {"id": "v1", "title": "Demo"})),
            ):
                async with TestClient(TestServer(app)) as client:
                    unauth = await client.post(
                        "/api/v1/metadata",
                        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
                    )
                    assert unauth.status == 401

                    auth = await client.post(
                        "/api/v1/metadata",
                        headers={"X-API-Key": "expected-secret-token"},
                        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
                    )
                    assert auth.status == 200
                    body = await auth.json()
                    assert body["metadata"]["platform"] == "youtube"
                    assert body["metadata"]["id"] == "v1"

        _run(_scenario())
