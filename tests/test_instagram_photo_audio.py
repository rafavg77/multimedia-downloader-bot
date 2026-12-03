"""Tests for Instagram photo-with-audio detection and asset extraction."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from downloader import (
    _extract_instagram_shortcode,
    _instagram_shortcode_to_media_id,
    _extract_instagram_photo_audio_assets,
    _format_download_error,
)


class TestInstagramPhotoAudio:
    def test_extract_shortcode(self):
        assert _extract_instagram_shortcode("https://www.instagram.com/p/DgcxB7bt27d/?evlk=abc") == "DgcxB7bt27d"
        assert _extract_instagram_shortcode("https://instagram.com/reel/DgNo3xUMf83/") == "DgNo3xUMf83"
        assert _extract_instagram_shortcode("https://www.instagram.com/tv/AbC_123-x/") == "AbC_123-x"
        assert _extract_instagram_shortcode("https://www.instagram.com/therookiemanager/") is None

    def test_shortcode_to_media_id(self):
        assert _instagram_shortcode_to_media_id("DgcxB7bt27d") == 4043322202286157533

    def test_extract_assets_licensed_music(self):
        item = {
            "user": {"username": "therookiemanager"},
            "image_versions2": {
                "candidates": [
                    {"width": 640, "height": 844, "url": "https://cdn.example/small.jpg"},
                    {"width": 1104, "height": 1456, "url": "https://cdn.example/large.jpg"},
                ]
            },
            "music_metadata": {
                "music_info": {
                    "music_asset_info": {
                        "progressive_download_url": "https://cdn.example/audio.mp4",
                        "duration_in_ms": 154618,
                    },
                    "music_consumption_info": {
                        "audio_asset_start_time_in_ms": 1500,
                        "overlap_duration_in_ms": 90000,
                    },
                }
            },
        }
        assets = _extract_instagram_photo_audio_assets(item)
        assert assets is not None
        assert assets["image_url"] == "https://cdn.example/large.jpg"
        assert assets["audio_url"] == "https://cdn.example/audio.mp4"
        assert assets["start_sec"] == 1.5
        assert assets["duration_sec"] == 90.0
        assert assets["username"] == "therookiemanager"

    def test_extract_assets_original_sound_carousel(self):
        item = {
            "user": {"username": "creator.test"},
            "carousel_media": [
                {
                    "image_versions2": {
                        "candidates": [
                            {"width": 1080, "height": 1350, "url": "https://cdn.example/slide1.jpg"}
                        ]
                    }
                }
            ],
            "music_metadata": {
                "original_sound_info": {
                    "progressive_download_url": "https://cdn.example/orig.mp4",
                    "duration_in_ms": 25000,
                }
            },
        }
        assets = _extract_instagram_photo_audio_assets(item)
        assert assets is not None
        assert assets["image_url"] == "https://cdn.example/slide1.jpg"
        assert assets["audio_url"] == "https://cdn.example/orig.mp4"
        assert assets["start_sec"] == 0.0
        assert assets["duration_sec"] == 25.0

    def test_extract_assets_plain_photo_returns_none(self):
        item = {
            "user": {"username": "someone"},
            "image_versions2": {
                "candidates": [{"width": 1080, "height": 1080, "url": "https://cdn.example/img.jpg"}]
            },
            "music_metadata": None,
        }
        assert _extract_instagram_photo_audio_assets(item) is None

    def test_format_download_error_instagram_no_video(self):
        msg = _format_download_error("ERROR: [Instagram] DgcxB7bt27d: No video formats found!")
        assert "no contiene video ni audio descargable" in msg
