"""Authenticated HTTP Download API for Multimedia Downloader Bot.

Exposes the bot's shared download engine over HTTP so external automation/agents
can reuse a single downloader and automatically report telemetry to Prometheus/Grafana.

All sensitive configuration (API key, host, port, header name) is read strictly
from environment variables—never hardcoded.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse

from aiohttp import web

from downloader import (
    download_video_with_metadata,
    extract_series_slug,
    extract_video_metadata,
    get_platform_folder,
    transcode_to_telegram_mp4,
    validate_url,
)
from metrics import (
    detect_platform,
    record_api_request,
    record_download_result,
    record_download_start,
    record_request,
    record_transcode_result,
    record_transcode_start,
    record_unauthorized_attempt,
    update_storage_metrics,
)

logger = logging.getLogger(__name__)

STREAM_CHUNK_SIZE = 64 * 1024  # 64 KiB

DOWNLOAD_DIR_KEY = web.AppKey("download_dir", Path)
SAVED_VIDEOS_DIR_KEY = web.AppKey("saved_videos_dir", Path)
API_KEY_HEADER_KEY = web.AppKey("api_key_header", str)


def _sanitize_url_for_log(raw_url: str) -> str:
    try:
        parsed = urlparse(raw_url)
        return urlunparse(parsed._replace(query="", fragment=""))
    except Exception:
        return "<invalid-url>"


def _safe_ascii_filename(filename: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._")
    return cleaned or "video.mp4"


def _encode_metadata_header(metadata: dict) -> str:
    raw = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def create_api_app(
    *,
    download_dir: Path,
    saved_videos_dir: Path,
    api_key: Optional[str] = None,
    api_key_header: Optional[str] = None,
) -> web.Application:
    """Create the aiohttp Application with API-key authentication middleware."""
    expected_key = (api_key if api_key is not None else os.getenv("MEDIABOT_API_KEY", "")).strip()
    header_name = (
        api_key_header
        if api_key_header is not None
        else os.getenv("MEDIABOT_API_KEY_HEADER", "X-API-Key")
    ).strip() or "X-API-Key"

    @web.middleware
    async def api_key_auth_middleware(request: web.Request, handler):
        if request.path == "/health":
            return await handler(request)

        endpoint = request.path
        t0 = time.time()

        if not expected_key:
            record_api_request(endpoint, "unavailable", time.time() - t0)
            logger.error("api_request_rejected_no_key_configured endpoint=%s", endpoint)
            return web.json_response(
                {"error": "API authentication key is not configured on the server"},
                status=503,
            )

        provided_key = (request.headers.get(header_name) or "").strip()
        if not provided_key or not hmac.compare_digest(
            provided_key.encode("utf-8"),
            expected_key.encode("utf-8"),
        ):
            record_unauthorized_attempt(f"api:{endpoint}")
            record_api_request(endpoint, "unauthorized", time.time() - t0)
            logger.warning(
                "api_unauthorized endpoint=%s remote=%s header=%s",
                endpoint,
                request.remote,
                header_name,
            )
            return web.json_response({"error": "Unauthorized"}, status=401)

        return await handler(request)

    app = web.Application(middlewares=[api_key_auth_middleware])
    app[DOWNLOAD_DIR_KEY] = download_dir.expanduser().resolve()
    app[SAVED_VIDEOS_DIR_KEY] = saved_videos_dir.expanduser().resolve()
    app[API_KEY_HEADER_KEY] = header_name

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": "multimedia-downloader-bot"})

    async def handle_metadata(request: web.Request) -> web.Response:
        endpoint = "/api/v1/metadata"
        t_start = time.time()
        try:
            payload = await request.json()
        except Exception:
            record_api_request(endpoint, "bad_request", time.time() - t_start)
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        url = str((payload or {}).get("url") or "").strip()
        if not url or not validate_url(url):
            record_api_request(endpoint, "bad_request", time.time() - t_start)
            return web.json_response({"error": "URL no válida o dominio no soportado"}, status=400)

        record_request("api_metadata", "authorized")
        platform = detect_platform(url)
        ok, msg, metadata = await extract_video_metadata(url)
        elapsed = time.time() - t_start
        if not ok:
            record_api_request(endpoint, "failed", elapsed)
            return web.json_response({"error": msg, "platform": platform}, status=502)

        metadata["platform"] = platform
        metadata["source_url"] = url
        record_api_request(endpoint, "success", elapsed)
        return web.json_response({"status": "ok", "metadata": metadata})

    async def handle_download(request: web.Request) -> web.StreamResponse:
        endpoint = "/api/v1/download"
        t_start = time.time()

        try:
            payload = await request.json()
        except Exception:
            record_api_request(endpoint, "bad_request", time.time() - t_start)
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        if not isinstance(payload, dict):
            record_api_request(endpoint, "bad_request", time.time() - t_start)
            return web.json_response({"error": "JSON payload must be an object"}, status=400)

        url = str(payload.get("url") or "").strip()
        save_copy = bool(payload.get("save", False))
        do_transcode = bool(payload.get("transcode", False))

        if not url or not validate_url(url):
            record_api_request(endpoint, "bad_request", time.time() - t_start)
            return web.json_response({"error": "URL no válida o dominio no soportado"}, status=400)

        platform = detect_platform(url)
        action = "api_save" if save_copy else "api"
        record_request("api_download", "authorized")
        logger.info(
            "api_download_requested platform=%s action=%s transcode=%s url=%s",
            platform,
            action,
            do_transcode,
            _sanitize_url_for_log(url),
        )

        base_download_dir: Path = app[DOWNLOAD_DIR_KEY]
        base_saved_dir: Path = app[SAVED_VIDEOS_DIR_KEY]
        base_download_dir.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="api_dl_", dir=str(base_download_dir)))

        t_dl = time.time()
        record_download_start(platform)
        download_recorded = False
        saved_rel_path: Optional[str] = None

        try:
            ok, status_msg, video_path, metadata = await download_video_with_metadata(url, temp_dir)
            dl_duration = time.time() - t_dl

            if not ok or not video_path or not video_path.exists():
                record_download_result(
                    platform=platform,
                    action=action,
                    success=False,
                    duration=dl_duration,
                    error_msg=status_msg,
                )
                download_recorded = True
                record_api_request(endpoint, "failed", time.time() - t_start)
                return web.json_response(
                    {"error": status_msg, "platform": platform},
                    status=502,
                )

            final_path = video_path
            if do_transcode:
                t_tc = time.time()
                record_transcode_start()
                tc_ok, tc_msg, tc_path = await transcode_to_telegram_mp4(video_path)
                record_transcode_result(
                    success=tc_ok,
                    duration=time.time() - t_tc,
                    skipped=(tc_msg == "transcode disabled"),
                )
                if tc_ok and tc_path.exists():
                    final_path = tc_path

            size_bytes = final_path.stat().st_size
            record_download_result(
                platform=platform,
                action=action,
                success=True,
                duration=dl_duration,
                size_bytes=size_bytes,
            )
            download_recorded = True

            if save_copy:
                platform_folder = get_platform_folder(platform)
                series_slug = extract_series_slug(url, platform)
                if series_slug:
                    safe_series = re.sub(r"[^a-zA-Z0-9_-]", "_", series_slug)
                    dest_dir = base_saved_dir / platform_folder / safe_series / "Season 01"
                else:
                    dest_dir = base_saved_dir / platform_folder
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_file = dest_dir / final_path.name
                shutil.copy2(final_path, dest_file)
                saved_rel_path = (
                    str(dest_file.relative_to(base_saved_dir))
                    if base_saved_dir in dest_file.parents
                    else dest_file.name
                )
                update_storage_metrics(base_saved_dir)

            safe_filename = _safe_ascii_filename(final_path.name)
            mime_type, _ = mimetypes.guess_type(final_path.name)
            content_type = mime_type or "video/mp4"

            enriched_meta = {
                **metadata,
                "platform": platform,
                "source_url": url,
                "filename": safe_filename,
                "size_bytes": size_bytes,
                "saved_path": saved_rel_path,
            }

            response = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": content_type,
                    "Content-Length": str(size_bytes),
                    "Content-Disposition": f'attachment; filename="{safe_filename}"',
                    "X-Media-Platform": platform,
                    "X-Media-Filename": safe_filename,
                    "X-Media-Metadata": _encode_metadata_header(enriched_meta),
                },
            )
            await response.prepare(request)

            with open(final_path, "rb") as fh:
                while True:
                    chunk = fh.read(STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    await response.write(chunk)

            await response.write_eof()
            record_api_request(endpoint, "success", time.time() - t_start)
            logger.info(
                "api_download_success platform=%s action=%s size_bytes=%d duration=%.2fs",
                platform,
                action,
                size_bytes,
                dl_duration,
            )
            return response

        except Exception as exc:
            if not download_recorded:
                record_download_result(
                    platform=platform,
                    action=action,
                    success=False,
                    duration=time.time() - t_dl,
                    error_msg=str(exc),
                )
            record_api_request(endpoint, "failed", time.time() - t_start)
            logger.exception("api_download_exception platform=%s error=%s", platform, exc)
            return web.json_response({"error": str(exc), "platform": platform}, status=500)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/v1/download", handle_download)
    app.router.add_post("/api/v1/metadata", handle_metadata)
    return app


async def start_api_server(
    *,
    download_dir: Path,
    saved_videos_dir: Path,
    host: Optional[str] = None,
    port: Optional[int] = None,
    api_key: Optional[str] = None,
    api_key_header: Optional[str] = None,
) -> Optional[web.AppRunner]:
    """Start the aiohttp download API server on the active asyncio event loop."""
    resolved_key = (api_key if api_key is not None else os.getenv("MEDIABOT_API_KEY", "")).strip()
    api_enabled_raw = os.getenv("API_ENABLED", "").strip().lower()
    if api_enabled_raw in {"0", "false", "no"}:
        logger.info("HTTP download API disabled via API_ENABLED=%s", api_enabled_raw)
        return None
    if not resolved_key and api_enabled_raw not in {"1", "true", "yes"}:
        logger.info("HTTP download API not started: MEDIABOT_API_KEY is not set")
        return None

    bind_host = (host if host is not None else os.getenv("API_HOST", "0.0.0.0")).strip() or "0.0.0.0"
    bind_port = int(port if port is not None else os.getenv("API_PORT", "8099"))

    app = create_api_app(
        download_dir=download_dir,
        saved_videos_dir=saved_videos_dir,
        api_key=resolved_key,
        api_key_header=api_key_header,
    )
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=bind_host, port=bind_port)
    await site.start()
    logger.info(
        "HTTP download API listening on %s:%d (auth_header=%s)",
        bind_host,
        bind_port,
        app[API_KEY_HEADER_KEY],
    )
    return runner


async def stop_api_server(runner: Optional[web.AppRunner]) -> None:
    """Gracefully shut down the aiohttp API server."""
    if runner is not None:
        await runner.cleanup()
        logger.info("HTTP download API stopped")
