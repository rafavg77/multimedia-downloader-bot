import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from downloader import (
    _format_episode_number,
    _resolve_nekoanime_stream,
    extract_series_slug,
    get_nekoanime_series_info,
    get_platform_folder,
    validate_url,
)
from metrics import detect_platform


SAMPLE_SERIES_HTML = """
<!doctype html>
<html>
<head>
    <meta property="og:title" content="Go! Princess Precure" />
    <meta property="og:image" content="https://cdn.nekoanime.mx/assets/images/animes/go-princess-precure.webp" />
</head>
<body>
    <script>
        var li = [[24633,1,"aaa"],[24634,2,"bbb"],[24635,12.5,"ccc"]];
    </script>
</body>
</html>
"""

SAMPLE_EPISODE_HTML = """
<!doctype html>
<html>
<head>
    <meta property="nekocode" content="token123456" />
</head>
<body></body>
</html>
"""


def test_nekoanime_url_validation_and_platform():
    assert validate_url("https://nekoanime.mx/go-princess-precure/") is True
    assert validate_url("https://nekoanime.mx/go-princess-precure/1/") is True
    assert detect_platform("https://nekoanime.mx/go-princess-precure/") == "nekoanime"
    assert get_platform_folder("nekoanime") == "nekoanime"
    assert extract_series_slug("https://nekoanime.mx/go-princess-precure/", "nekoanime") == "go-princess-precure"
    assert extract_series_slug("https://nekoanime.mx/go-princess-precure/5/", "nekoanime") == "go-princess-precure"
    assert extract_series_slug("https://nekoanime.mx/terms/", "nekoanime") is None


def test_format_episode_number():
    assert _format_episode_number(1) == "01"
    assert _format_episode_number(50) == "50"
    assert _format_episode_number(12.0) == "12"
    assert _format_episode_number(12.5) == "12.5"


def test_get_nekoanime_series_info_parses_html():
    with patch("downloader._fetch_text", return_value=SAMPLE_SERIES_HTML):
        info = get_nekoanime_series_info("https://nekoanime.mx/go-princess-precure/")

    assert info is not None
    assert info["platform"] == "nekoanime"
    assert info["title"] == "Go! Princess Precure"
    assert info["slug"] == "go-princess-precure"
    assert info["total_episodes"] == 3
    assert info["episodes"] == [1, 2, 12.5]
    assert info["poster_url"] == "https://cdn.nekoanime.mx/assets/images/animes/go-princess-precure.webp"
    assert info["current_episode"] is None


def test_get_nekoanime_series_info_skips_reserved_paths():
    assert get_nekoanime_series_info("https://nekoanime.mx/terms/") is None
    assert get_nekoanime_series_info("https://nekoanime.mx/directorio/") is None


def test_resolve_nekoanime_stream_success():
    fake_get_resp = MagicMock()
    fake_get_resp.__enter__.return_value = fake_get_resp
    fake_get_resp.read.return_value = SAMPLE_EPISODE_HTML.encode("utf-8")

    fake_opener = MagicMock()
    fake_opener.open.return_value = fake_get_resp

    info_payload = {
        "servers": json.dumps([["Kate", "HD", 30929]]),
        "randomApiKey": "randkey999",
    }
    media_payload = {
        "local": True,
        "hls": True,
        "server": "https://nekoanime.mx",
        "slash": "/",
        "type": "nekomedia",
        "id": "abc",
        "numbercod": "def",
        "session": "ghi",
    }

    with (
        patch("downloader.build_opener", return_value=fake_opener),
        patch("downloader._nekoanime_post_form", side_effect=[info_payload, media_payload]),
    ):
        stream_url, headers, custom_title = _resolve_nekoanime_stream(
            "https://nekoanime.mx/go-princess-precure/1/"
        )

    assert stream_url == "https://nekoanime.mx/nekomedia/abc/def/ghi/"
    assert headers["Referer"] == "https://nekoanime.mx/"
    assert headers["Origin"] == "https://nekoanime.mx"
    assert custom_title == "go-princess-precure - S01E01"
